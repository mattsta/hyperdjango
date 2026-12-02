"""In-process cProfile of the model-*construction* hot paths.

Sibling of profile_list_cprofile.py / profile_write_cprofile.py, but pointed at
the construction layer instead of an HTTP endpoint: this is the harness to run
before touching anything in the validation engine's ``__init__`` / native-init
machinery, because it answers two questions at once.

1. **Eligibility** — which construction path does a given class actually take?
   The engine has three: the ultra-fast path (``init_model_full`` in one native
   call, installed as a specialised closure ``__init__``), the hybrid path
   (native init for scalar fields + a Python loop for nested/complex ones), and
   ``from_record`` (the ORM read path, which bypasses ``__init__`` entirely).
   A construction optimisation that only fires on the ultra-fast path is worth
   nothing if the classes in the request path are hybrid.

2. **Share** — how much of a construction-heavy workload is construction, as a
   top-30-by-self-time table, so a proposed optimisation can be sized against
   the profile before it is written.

Workloads (each sized so a single run takes >= MIN_RUN_SECONDS, repeated
MULTI_RUN times with the median reported and the spread printed):

  scalar_kwargs      — ultra-fast class, ``C(a=..., b=..., c=...)``
  scalar_dict        — ultra-fast class, ``C(**row)``
  scalar_validate    — ultra-fast class, ``C.model_validate(row)``
  orm_scalar_kwargs  — ORM Model whose fields are all scalars
  orm_no_timestamps  — control: the same fields without TimestampMixin, to show
                       what the mixin's datetime columns cost the fast path
  orm_enum           — ORM Model with an enum column (coercion is a call)
  orm_factory_default — ORM Model whose defaults are produced per instance
  orm_realistic      — ORM Model with the field mix real tables carry
                       (datetime from TimestampMixin, JSONB dict, optional FK)
  orm_from_record    — ORM read path, for contrast with the __init__ paths
  bulk_validated     — the batch shape: validate_model_batch + per-row
                       construction, i.e. what bulk_create_validated pays
                       before it reaches the INSERT

Outputs:
  logs/profile_construction_cprofile.prof  — pstats binary dump
  logs/profile_construction_cprofile.txt   — top-30 by cumulative + self time
  logs/profile_construction_cprofile.json  — structured results + eligibility

Run: uv run python scripts/profile_construction_cprofile.py
     uv run python scripts/profile_construction_cprofile.py scalar_kwargs bulk_validated
     uv run python scripts/profile_construction_cprofile.py --eligibility-only
"""

import cProfile
import enum
import io
import json
import pstats
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as OrmField
from hyperdjango.models import Model
from hyperdjango.validation.core.batch import validate_model_batch
from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.model import BaseModel

LOGS = Path(__file__).resolve().parent.parent / "logs"

# Stability rule (matches the sibling profilers): every run >= 5s wall time, at
# least 3 runs, median reported with the spread visible.
MIN_RUN_SECONDS = 5.0
MULTI_RUN = 3
CALIBRATION_BATCH = 20_000


# ── Shapes under test ──────────────────────────────────────────────────────


class ScalarModel(BaseModel):
    """Three scalar fields with constraints — the ultra-fast-eligible shape."""

    name: str = Field(max_length=64)
    age: int = Field(ge=0, le=200)
    score: int = Field(ge=0)


class OrmScalar(TimestampMixin, Model):
    """ORM model whose declared fields are all constrained scalars."""

    class Meta:
        table = "profile_construction_orm_scalar"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    score: int = OrmField(default=0)


class OrmRealistic(TimestampMixin, Model):
    """ORM model with the field mix production tables actually carry."""

    class Meta:
        table = "profile_construction_orm_realistic"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    slug: str = OrmField(max_length=200)
    body: str = OrmField(default="")
    author_id: int = OrmField(default=0)
    score: int = OrmField(default=0)
    metadata: dict[str, str] = OrmField(default_factory=dict)
    published_at: datetime | None = OrmField(default=None)


class Visibility(enum.Enum):
    """A status column of the kind real tables carry."""

    DRAFT = "draft"
    PUBLISHED = "published"


class OrmEnum(TimestampMixin, Model):
    """ORM model carrying an enum column — the shape enum coercion decides.

    Coercing a text column's str into a member is a call, which for a long time
    meant a Python closure and therefore a hybrid class. This workload is what
    says whether making that call natively was worth it.
    """

    class Meta:
        table = "profile_construction_orm_enum"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    visibility: Visibility = OrmField(default=Visibility.DRAFT)


class OrmFactoryDefault(TimestampMixin, Model):
    """ORM model whose defaults have to be produced once per instance.

    ``default="now()"`` becomes a factory, and a ``dict`` literal default is one
    object owned by the class, so both have to be produced at construction time
    rather than shared between instances.
    """

    class Meta:
        table = "profile_construction_orm_factory_default"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    joined_at: datetime = OrmField(default="now()")
    settings: dict[str, str] = OrmField(default_factory=dict)


class OrmCollection(TimestampMixin, Model):
    """ORM model carrying a parameterised collection column.

    A `list[str]` validated its items in a Python loop, so a class declaring one
    was hybrid however many of its other fields compiled — the same
    all-or-nothing rule that timestamps, enums and per-instance defaults used to
    trip. The other six columns here are the realistic mix, so what this
    workload reports is the cost of one collection field to a whole row.
    """

    class Meta:
        table = "profile_construction_orm_collection"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    slug: str = OrmField(max_length=200)
    author_id: int = OrmField(default=0)
    score: int = OrmField(default=0)
    tags: list[str] = OrmField(default_factory=list)
    published_at: datetime | None = OrmField(default=None)


class OrmVector(TimestampMixin, Model):
    """The embedding-row shape, which is where a long collection actually bites.

    A pgvector column is annotated `list[float]`, and an embedding is hundreds
    or thousands of elements — so the per-item work that used to be a Python
    loop was not a rounding error on this row, it was the row. The bundled
    semantic-search service declares exactly this shape.
    """

    class Meta:
        table = "profile_construction_orm_vector"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    body: str = OrmField(default="")
    embedding: list[float] = OrmField(default_factory=list)


class OrmNoTimestamps(Model):
    """Control shape: the same scalar fields as OrmScalar, no TimestampMixin.

    Isolates whether the mixin's ``datetime`` columns are what push an ORM model
    off the ultra-fast construction path. Nothing in the platform is declared
    this way — every Model is required to carry TimestampMixin — so this class
    exists purely as the diagnostic control.
    """

    class Meta:
        table = "profile_construction_orm_no_timestamps"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    score: int = OrmField(default=0)


@dataclass(frozen=True, slots=True)
class Eligibility:
    """Which construction path a class resolves to, and why."""

    cls_name: str
    use_ultra_fast: bool
    full_native: bool
    has_nested_fields: bool
    has_custom_validators: bool
    needs_post_init: bool
    has_compiled_specs: bool
    init_is_managed: bool
    new_is_object_new: bool
    native_fields: tuple[str, ...]
    demoting_fields: tuple[str, ...]

    @property
    def path(self) -> str:
        if self.use_ultra_fast and not self.needs_post_init:
            return "ultra-fast"
        if self.has_compiled_specs and self.has_nested_fields:
            return "hybrid"
        return "python"

    @property
    def why(self) -> str:
        """One line naming the fields that cost this class the ultra-fast path."""
        if self.path == "ultra-fast":
            return "all fields compile to native constraints"
        if self.has_custom_validators:
            return "custom validators"
        if self.demoting_fields:
            return "fields off the native path: " + ", ".join(self.demoting_fields)
        if self.needs_post_init:
            return "private attrs or model_post_init override"
        return "no native field specs"


@dataclass(slots=True)
class WorkloadResult:
    """Measured rate for one construction workload."""

    name: str
    iterations_per_run: int
    run_seconds: list[float] = field(default_factory=list)

    @property
    def rates(self) -> list[float]:
        return [self.iterations_per_run / s for s in self.run_seconds]

    @property
    def median_rate(self) -> float:
        return statistics.median(self.rates)

    @property
    def spread_pct(self) -> float:
        rates = self.rates
        if not rates or self.median_rate == 0.0:
            return 0.0
        return (max(rates) - min(rates)) / self.median_rate * 100.0

    @property
    def ns_per_op(self) -> float:
        return 1e9 / self.median_rate if self.median_rate else 0.0


def describe(cls: type) -> Eligibility:
    """Read the construction-path flags the metaclass stamped onto a class.

    dynamic-attr: ``__init__._dhi_managed`` is read with getattr because the
    inherited ``__init__`` may be an arbitrary user function that legitimately
    carries no such tag — the attribute is not a property of a class we own.
    """
    native = cls.__dhi_native_init_specs__ or ()
    nested = cls.__dhi_nested_field_specs__ or ()
    return Eligibility(
        cls_name=cls.__name__,
        use_ultra_fast=cls.__dhi_use_ultra_fast__,
        full_native=cls.__dhi_full_native__,
        has_nested_fields=cls.__dhi_has_nested_fields__,
        has_custom_validators=cls.__dhi_has_custom_validators__,
        needs_post_init=cls.__dhi_needs_post_init__,
        has_compiled_specs=cls.__dhi_compiled_specs__ is not None,
        # dynamic-attr: `_dhi_managed` is a marker the metaclass stamps on the
        # __init__ it generates; a user-written __init__ inherited into the MRO
        # legitimately lacks it, so the probe is the eligibility test itself.
        init_is_managed=getattr(cls.__init__, "_dhi_managed", False),
        new_is_object_new=cls.__new__ is object.__new__,
        native_fields=tuple(spec[0] for spec in native),
        demoting_fields=tuple(spec[0] for spec in nested),
    )


# ── Workloads ──────────────────────────────────────────────────────────────

_SCALAR_ROW: dict[str, object] = {"name": "alice", "age": 30, "score": 7}
_ORM_SCALAR_ROW: dict[str, object] = {"title": "A title", "score": 3}
_ORM_REALISTIC_ROW: dict[str, object] = {
    "title": "A title",
    "slug": "a-title",
    "body": "body text",
    "author_id": 1,
    "score": 3,
}
# Three tags, which is what a tagged row carries in practice — enough that the
# per-item work is visible and not so many that the row becomes a list
# benchmark wearing a model's clothes.
_ORM_COLLECTION_ROW: dict[str, object] = {
    "title": "A title",
    "slug": "a-title",
    "author_id": 1,
    "score": 3,
    "tags": ["alpha", "beta", "gamma"],
}
# 1536 elements: the dimension of the embeddings the bundled semantic-search
# service stores, so the per-item cost is measured at the size it is paid at.
_ORM_VECTOR_ROW: dict[str, object] = {
    "title": "A title",
    "body": "body text",
    "embedding": [i * 0.001 for i in range(1536)],
}
_FROM_RECORD_ROW: dict[str, object] = {
    "id": 1,
    "title": "A title",
    "slug": "a-title",
    "body": "body text",
    "author_id": 1,
    "score": 3,
    "metadata": {},
    "published_at": None,
    "created_at": datetime.now(UTC),
    "updated_at": datetime.now(UTC),
}
_BULK_ROWS: list[dict[str, object]] = [
    {"name": f"user{i}", "age": i % 90, "score": i % 11} for i in range(100)
]


def w_scalar_kwargs(n: int) -> None:
    for _ in range(n):
        ScalarModel(name="alice", age=30, score=7)


def w_scalar_dict(n: int) -> None:
    row = _SCALAR_ROW
    for _ in range(n):
        ScalarModel(**row)


def w_scalar_validate(n: int) -> None:
    row = _SCALAR_ROW
    for _ in range(n):
        ScalarModel.model_validate(row)


def w_orm_scalar_kwargs(n: int) -> None:
    for _ in range(n):
        OrmScalar(title="A title", score=3)


def w_orm_no_timestamps(n: int) -> None:
    for _ in range(n):
        OrmNoTimestamps(title="A title", score=3)


def w_orm_enum(n: int) -> None:
    for _ in range(n):
        OrmEnum(title="A title", visibility="published")


def w_orm_factory_default(n: int) -> None:
    for _ in range(n):
        OrmFactoryDefault(title="A title")


def w_orm_realistic(n: int) -> None:
    row = _ORM_REALISTIC_ROW
    for _ in range(n):
        OrmRealistic(**row)


def w_orm_collection(n: int) -> None:
    row = _ORM_COLLECTION_ROW
    for _ in range(n):
        OrmCollection(**row)


def w_orm_vector(n: int) -> None:
    row = _ORM_VECTOR_ROW
    for _ in range(n):
        OrmVector(**row)


def w_orm_from_record(n: int) -> None:
    row = _FROM_RECORD_ROW
    for _ in range(n):
        OrmRealistic.from_record(dict(row))


def w_bulk_validated(n: int) -> None:
    """One iteration == one 100-row batch, as bulk_create_validated shapes it."""
    rows = _BULK_ROWS
    for _ in range(n):
        validate_model_batch(rows, ScalarModel)
        [ScalarModel(**r) for r in rows]


@dataclass(frozen=True, slots=True)
class Workload:
    name: str
    fn: Callable[[int], None]
    cls: type
    note: str


WORKLOADS: tuple[Workload, ...] = (
    Workload("scalar_kwargs", w_scalar_kwargs, ScalarModel, "C(a=..., b=...)"),
    Workload("scalar_dict", w_scalar_dict, ScalarModel, "C(**row)"),
    Workload("scalar_validate", w_scalar_validate, ScalarModel, "C.model_validate"),
    Workload("orm_scalar_kwargs", w_orm_scalar_kwargs, OrmScalar, "ORM all-scalar"),
    Workload(
        "orm_no_timestamps",
        w_orm_no_timestamps,
        OrmNoTimestamps,
        "ORM control, no mixin",
    ),
    Workload("orm_enum", w_orm_enum, OrmEnum, "ORM with an enum column"),
    Workload(
        "orm_factory_default",
        w_orm_factory_default,
        OrmFactoryDefault,
        "ORM with per-instance defaults",
    ),
    Workload("orm_realistic", w_orm_realistic, OrmRealistic, "ORM production mix"),
    Workload(
        "orm_collection",
        w_orm_collection,
        OrmCollection,
        "ORM with a list[str] column",
    ),
    Workload(
        "orm_vector",
        w_orm_vector,
        OrmVector,
        "ORM with a 1536-element embedding",
    ),
    Workload("orm_from_record", w_orm_from_record, OrmRealistic, "ORM read path"),
    Workload("bulk_validated", w_bulk_validated, ScalarModel, "100-row batch"),
)


def calibrate(fn: Callable[[int], None]) -> int:
    """Return the iteration count that makes one run take >= MIN_RUN_SECONDS."""
    fn(min(CALIBRATION_BATCH, 2_000))  # warm the path before timing it
    start = time.perf_counter()
    fn(CALIBRATION_BATCH)
    per_iter = (time.perf_counter() - start) / CALIBRATION_BATCH
    if per_iter <= 0.0:
        return CALIBRATION_BATCH * 100
    return max(CALIBRATION_BATCH, int(MIN_RUN_SECONDS / per_iter) + 1)


def main() -> int:
    LOGS.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    eligibility_only = "--eligibility-only" in args
    selected = {a for a in args if not a.startswith("--")}
    workloads = [w for w in WORKLOADS if not selected or w.name in selected]
    if not workloads:
        print(f"no workload matches {sorted(selected)}")
        print(f"available: {', '.join(w.name for w in WORKLOADS)}")
        return 1

    print("=== cProfile: model construction paths ===")
    print(f"  Workloads: {', '.join(w.name for w in workloads)}")
    print(f"  Runs per workload: {MULTI_RUN} (each >= {MIN_RUN_SECONDS:.0f}s)")

    seen: dict[str, Eligibility] = {}
    for w in workloads:
        if w.cls.__name__ not in seen:
            seen[w.cls.__name__] = describe(w.cls)
    print("\n=== Construction-path eligibility ===")
    header = f"  {'class':20s} {'path':12s} {'ultra':6s} {'fullnat':8s} {'nested':7s} {'specs':6s} {'managed':8s}"
    print(header)
    for e in seen.values():
        print(
            f"  {e.cls_name:20s} {e.path:12s} {str(e.use_ultra_fast):6s} "
            f"{str(e.full_native):8s} {str(e.has_nested_fields):7s} "
            f"{str(e.has_compiled_specs):6s} {str(e.init_is_managed):8s}"
        )
        print(f"  {'':20s} why: {e.why}")

    if eligibility_only:
        return 0

    profiler = cProfile.Profile()
    results: list[WorkloadResult] = []
    for w in workloads:
        iters = calibrate(w.fn)
        res = WorkloadResult(name=w.name, iterations_per_run=iters)
        print(f"\n  {w.name}: {iters} iters x {MULTI_RUN} runs ({w.note})")
        for _ in range(MULTI_RUN):
            start = time.perf_counter()
            profiler.enable()
            w.fn(iters)
            profiler.disable()
            res.run_seconds.append(time.perf_counter() - start)
        results.append(res)
        print(
            f"    median {res.median_rate:,.0f}/s  "
            f"({res.ns_per_op:,.0f} ns/op)  spread {res.spread_pct:.1f}%  "
            f"runs {[f'{r:,.0f}' for r in res.rates]}"
        )

    prof_path = LOGS / "profile_construction_cprofile.prof"
    profiler.dump_stats(str(prof_path))

    report: list[str] = []
    report.append("# cProfile Report — model construction paths")
    report.append("")
    report.append("## Construction-path eligibility")
    report.append(header)
    for e in seen.values():
        report.append(
            f"  {e.cls_name:20s} {e.path:12s} ultra={e.use_ultra_fast} "
            f"full_native={e.full_native} nested={e.has_nested_fields} "
            f"custom_validators={e.has_custom_validators} "
            f"post_init={e.needs_post_init} specs={e.has_compiled_specs} "
            f"managed_init={e.init_is_managed} new_is_object={e.new_is_object_new}"
        )
        report.append(f"  {'':20s} why: {e.why}")
        report.append(f"  {'':20s} native fields: {', '.join(e.native_fields) or '-'}")
    report.append("")
    report.append("## Rates")
    for r in results:
        report.append(
            f"  {r.name:20s} {r.median_rate:>14,.0f}/s  {r.ns_per_op:>10,.0f} ns/op  "
            f"spread {r.spread_pct:.1f}%"
        )
    report.append("")

    for sort_key, title in (("cumulative", "CUMULATIVE"), ("tottime", "SELF (TOTAL)")):
        buf = io.StringIO()
        stats = pstats.Stats(profiler, stream=buf)
        stats.strip_dirs()
        stats.sort_stats(sort_key)
        report.append("=" * 80)
        report.append(f"Top 30 by {title} time")
        report.append("=" * 80)
        stats.print_stats(30)
        report.append(buf.getvalue())

    report_path = LOGS / "profile_construction_cprofile.txt"
    report_path.write_text("\n".join(report))

    ranking_stats = pstats.Stats(profiler)
    ranking_stats.strip_dirs()
    total_tt = sum(v[2] for v in ranking_stats.stats.values())
    ranked = sorted(ranking_stats.stats.items(), key=lambda kv: kv[1][2], reverse=True)
    top_entries: list[dict[str, float | str | int]] = []
    for (fname, lineno, func), (cc, _nc, tt, ct, _callers) in ranked[:30]:
        top_entries.append(
            {
                "function": f"{fname}:{lineno}:{func}",
                "call_count": cc,
                "tottime_s": round(tt, 4),
                "cumtime_s": round(ct, 4),
                "pct_of_total": round(tt / total_tt * 100, 2) if total_tt else 0.0,
            }
        )

    json_path = LOGS / "profile_construction_cprofile.json"
    json_path.write_text(
        json.dumps(
            {
                "min_run_seconds": MIN_RUN_SECONDS,
                "multi_run": MULTI_RUN,
                "eligibility": [
                    {
                        "class": e.cls_name,
                        "path": e.path,
                        "use_ultra_fast": e.use_ultra_fast,
                        "full_native": e.full_native,
                        "has_nested_fields": e.has_nested_fields,
                        "has_custom_validators": e.has_custom_validators,
                        "needs_post_init": e.needs_post_init,
                        "has_compiled_specs": e.has_compiled_specs,
                        "init_is_managed": e.init_is_managed,
                        "new_is_object_new": e.new_is_object_new,
                        "why": e.why,
                        "native_fields": list(e.native_fields),
                        "demoting_fields": list(e.demoting_fields),
                    }
                    for e in seen.values()
                ],
                "workloads": [
                    {
                        "name": r.name,
                        "iterations_per_run": r.iterations_per_run,
                        "median_rate_per_s": round(r.median_rate, 1),
                        "ns_per_op": round(r.ns_per_op, 1),
                        "spread_pct": round(r.spread_pct, 2),
                        "run_seconds": [round(s, 4) for s in r.run_seconds],
                    }
                    for r in results
                ],
                "total_tottime_s": round(total_tt, 3),
                "top_30_by_tottime": top_entries,
            },
            indent=2,
        )
    )

    print("\n=== Top 15 by SELF time ===")
    print(f"  {'rank':>4} {'tottime(s)':>10} {'pct':>7} {'calls':>10}  function")
    for idx, entry in enumerate(top_entries[:15], start=1):
        print(
            f"  {idx:>4} {entry['tottime_s']:>10.3f} {entry['pct_of_total']:>6.2f}% "
            f"{entry['call_count']:>10}  {entry['function']}"
        )

    print(f"\n  Raw profile: {prof_path}")
    print(f"  Text report: {report_path}")
    print(f"  JSON report: {json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
