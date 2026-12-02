"""Thread scaling of the two ways a queryset mixin can reach its base.

A soft-delete, versioned or tenant model compiles every query through its
queryset mixins' hooks, and each hook hands on to whatever follows it in the
composed class's MRO. With a zero-argument ``super()`` that hand-on loads the
method's ``__class__`` closure cell — one object every thread in the process
shares — once per hook per query. With the successor bound on the composed
class at class creation (``hyperdjango.mrobind.bind_mro_successors``) it is one
attribute read off ``type(self)``.

The two shapes are measured in ONE process, arm after arm, so the answer does
not depend on two runs of a loaded host agreeing with each other:

``hit_super``    the cache-hit hooks (``_mixin_cache_key`` and
                 ``_collect_mixin_params``) of a tenant + soft-delete
                 composition written with ``super()`` — the shape before;
``hit_bound``    the same hooks on the framework's querysets, as shipped;
``tree_super``   ``_build_where_tree`` through the ``super()`` composition;
``tree_bound``   the same through the framework's composition;
``tree_base``    ``QuerySet._build_where_tree`` alone, on a model with no
                 mixin — the floor the mixin hooks sit on, so a ``tree_*`` row
                 that stops short of the control can be read against what the
                 ORM's own tree build allows;
``hit_many`` / ``tree_many``  the bound hooks round-robin over four models,
                 each with a composed queryset class of its own. The hooks'
                 code is shared by every class they are composed into and the
                 successor is read off ``type(self)``, so a request that
                 touches several mixin models hands one attribute-load site
                 several receiver classes; these arms say whether that
                 specialisation holds. ``hit_many_super`` is the same
                 round-robin over four ``super()`` compositions, the before
                 of that question.

Each thread activates a tenant of its own, so the tenant hook takes its scoped
branch and binds a value.

Usage:
    uv run python scripts/bench_mixin_queryset_shape_scaling.py --label next
    uv run python scripts/bench_mixin_queryset_shape_scaling.py --compare base next

Writes ``logs/mixin_queryset_shape_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.conf import get_setting  # noqa: E402
from hyperdjango.immortal import pin_class  # noqa: E402
from hyperdjango.mixins import SoftDeleteMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query import QuerySet  # noqa: E402
from hyperdjango.sqlident import qi  # noqa: E402
from hyperdjango.tenancy import (  # noqa: E402
    TenantKind,
    TenantMixin,
    get_tenant,
    set_tenant,
)
from hyperdjango.where import WhereNode  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)


class ArmRow(TenantMixin, SoftDeleteMixin):
    """A tenant-scoped soft-delete model: the framework's composition."""

    class Meta:
        table = "bench_mixin_arm_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class ArmRowB(TenantMixin, SoftDeleteMixin):
    class Meta:
        table = "bench_mixin_arm_rows_b"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class ArmRowC(SoftDeleteMixin, TenantMixin):
    class Meta:
        table = "bench_mixin_arm_rows_c"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class ArmRowD(SoftDeleteMixin, TenantMixin):
    class Meta:
        table = "bench_mixin_arm_rows_d"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


#: Four models, four composed queryset classes.
MANY: tuple[type, ...] = (ArmRow, ArmRowB, ArmRowC, ArmRowD)


class ArmPlain(Model):
    """No mixin: the base tree build the mixin hooks sit on."""

    class Meta:
        table = "bench_mixin_arm_plain"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


# ── The shape before: each hook reaches its base through super() ──────────


class SuperSoftDeleteQuerySet(QuerySet):
    def __init__(self, *args, include_deleted=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._include_deleted = include_deleted

    def _clone(self, **kwargs):
        qs = super()._clone(**kwargs)
        qs._include_deleted = self._include_deleted
        return qs

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        root = super()._build_where_tree(table_alias, join_aliases)
        if not self._include_deleted:
            col = (
                f"{qi(table_alias)}.{qi('is_deleted')}"
                if table_alias
                else qi("is_deleted")
            )
            root.children.append(WhereNode(template=f"{col} = FALSE"))
        return root

    def _mixin_cache_key(self):
        return ("sd", self._include_deleted) + super()._mixin_cache_key()


class SuperTenantQuerySet(QuerySet):
    def __init__(self, *args, unscoped: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._unscoped = unscoped

    def _clone(self, **kwargs):
        qs = super()._clone(**kwargs)
        qs._unscoped = self._unscoped
        return qs

    def _tenant_scope(self):
        if self._unscoped:
            return "unscoped"
        tenant = get_tenant()
        if tenant is not None:
            return ("scoped", tenant)
        return "empty" if get_setting("TENANT_STRICT") else "unscoped"

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        root = super()._build_where_tree(table_alias, join_aliases)
        scope = self._tenant_scope()
        if isinstance(scope, tuple):
            col = (
                f"{qi(table_alias)}.{qi('tenant_id')}"
                if table_alias
                else qi("tenant_id")
            )
            root.children.append(
                WhereNode(template=f"{col} = {{}}", bind_values=[scope[1].tenant_id])
            )
        elif scope == "empty":
            root.children.append(WhereNode(template="1 = 0", bind_values=[]))
        return root

    def _mixin_cache_key(self):
        scope = self._tenant_scope()
        key = ("scoped", scope[1].tenant_id) if isinstance(scope, tuple) else scope
        return ("t", key) + super()._mixin_cache_key()

    def _collect_mixin_params(self, params):
        super()._collect_mixin_params(params)
        scope = self._tenant_scope()
        if isinstance(scope, tuple):
            params.append(scope[1].tenant_id)


class SuperComposed(SuperTenantQuerySet, SuperSoftDeleteQuerySet):
    """The composition ``ModelMeta`` builds, with the hooks written as before."""


class SuperComposedB(SuperTenantQuerySet, SuperSoftDeleteQuerySet):
    """A second class of the same composition, as a second model gets."""


class SuperComposedC(SuperSoftDeleteQuerySet, SuperTenantQuerySet):
    """The other listing order."""


class SuperComposedD(SuperSoftDeleteQuerySet, SuperTenantQuerySet):
    """A fourth model's class."""


SUPER_MANY: tuple[tuple[type, type], ...] = (
    (SuperComposed, ArmRow),
    (SuperComposedB, ArmRowB),
    (SuperComposedC, ArmRowC),
    (SuperComposedD, ArmRowD),
)

# Pinned the way ``pin_manager_queryset`` pins a model's own queryset class, so
# the arms differ in the hand-on and nothing else.
for _composed, _model in SUPER_MANY:
    pin_class(_composed)


def _own_tenant(index: int) -> None:
    set_tenant(index + 1, kind=TenantKind.TENANT, slug=f"t-{index}")


def make_hit_super(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    queryset = SuperComposed(ArmRow).filter()
    params: list[int] = []

    def work(_i: int) -> None:
        queryset._mixin_cache_key()
        params.clear()
        queryset._collect_mixin_params(params)

    return work


def make_hit_bound(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    queryset = ArmRow.objects.filter()
    params: list[int] = []

    def work(_i: int) -> None:
        queryset._mixin_cache_key()
        params.clear()
        queryset._collect_mixin_params(params)

    return work


def make_tree_super(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    queryset = SuperComposed(ArmRow).filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_tree_bound(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    queryset = ArmRow.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_hit_many(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    a, b, c, d = (model.objects.filter() for model in MANY)
    params: list[int] = []

    def work(_i: int) -> None:
        for queryset in (a, b, c, d):
            queryset._mixin_cache_key()
            params.clear()
            queryset._collect_mixin_params(params)

    return work


def make_hit_many_super(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    a, b, c, d = (composed(model).filter() for composed, model in SUPER_MANY)
    params: list[int] = []

    def work(_i: int) -> None:
        for queryset in (a, b, c, d):
            queryset._mixin_cache_key()
            params.clear()
            queryset._collect_mixin_params(params)

    return work


def make_tree_many(index: int) -> Callable[[int], None]:
    _own_tenant(index)
    a, b, c, d = (model.objects.filter() for model in MANY)

    def work(_i: int) -> None:
        for queryset in (a, b, c, d):
            queryset._build_where_tree()

    return work


def make_tree_base(_index: int) -> Callable[[int], None]:
    queryset = ArmPlain.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


SHAPES: dict[str, Callable[[int], Callable[[int], None]]] = {
    "hit_super": make_hit_super,
    "hit_bound": make_hit_bound,
    "tree_super": make_tree_super,
    "tree_bound": make_tree_bound,
    "tree_base": make_tree_base,
    "hit_many_super": make_hit_many_super,
    "hit_many": make_hit_many,
    "tree_many": make_tree_many,
}


@dataclass(frozen=True, slots=True)
class ShapeCurve:
    shape: str
    ops_per_sec: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[ShapeCurve, ...]


def _curve(name: str, result: ScalingResult) -> ShapeCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return ShapeCurve(
        shape=name,
        ops_per_sec=ops,
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(name, measure_scaling(maker, THREADS, seconds, label=name))
        for name, maker in SHAPES.items()
    )
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"queryset mixin hand-on shape scaling — {report.label}")
    print(
        "  control (no shared state): "
        + "  ".join(f"{n}:{report.control_speedup[n]:.2f}x" for n in report.threads)
    )
    for curve in report.curves:
        print(f"  {curve.shape}:")
        for n in report.threads:
            share = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} ops/s"
                f"  {curve.speedup[n]:>5.2f}x  {share:>4.0f}% of control"
            )


def _load(label: str) -> dict[str, list[dict[str, dict[str, float]]]]:
    path = LOGS / f"mixin_queryset_shape_scaling_{label}.json"
    return json.loads(path.read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    print(f"queryset mixin hand-on shape scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['shape']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x"
                f" → {cb['speedup'][n]:.2f}x"
            )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"mixin_queryset_shape_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
