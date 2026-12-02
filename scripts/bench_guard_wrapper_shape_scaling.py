"""Thread scaling of the shapes a ``@guard`` route handler can take.

``@guard(...)`` hands the router a callable that, on every request, reads the
route's compiled spec and the handler it protects, evaluates the chain and
awaits the handler. Where it reads those two from is the whole question: a
nested function reads them out of two closure CELLS every thread serving the
route shares, and a shared cell does not parallelise however immortal what it
holds is (``docs/performance-ramp.md`` rule 4). This harness prices the ways
out in ONE process, alternating, each wrapping the same one-line handler and
the same pinned, empty spec, so the wrapper is the only difference:

``closure``            the old decorator: a nested ``async def`` reading
                       ``spec`` and ``func`` from its cells, nothing pinned;
``closure_pinned``     the same, with the function, spec and handler pinned —
                       what pinning buys while the cells stay;
``instance_pinned``    a pinned instance of a class whose ``__call__`` reads
                       ``self.spec`` / ``self.func`` from slots — the shape
                       the decorator now returns;
``bound_method``       a pinned bound method of a pinned record, the shape the
                       compiled organization checks use — listed because it
                       cannot carry the route's own ``__dict__`` (a bound
                       method forwards attribute reads to its shared function),
                       so the scanner could not find the spec on it;
``evaluate_only``      ``evaluate_guard`` on the empty spec with no wrapper —
                       the floor every shape above stands on;
``principal_only``,    the evaluator's two steps on an empty spec, each on
``context_only``       its own: the principal type check and the
                       ``GuardContext`` every guarded request builds;
``handler_only``       the bare handler with no guard, the ceiling.

Usage:
    uv run python scripts/bench_guard_wrapper_shape_scaling.py
    uv run python scripts/bench_guard_wrapper_shape_scaling.py --label next

Writes ``logs/guard_wrapper_shape_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Coroutine
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_str,
)
from benchmarks.scaling.workloads._orgs_fixtures import org_request  # noqa: E402
from hyperdjango.auth.user import SessionUser  # noqa: E402
from hyperdjango.guard.decorator import GuardedHandler  # noqa: E402
from hyperdjango.guard.evaluator import (  # noqa: E402
    _RedirectDenial,
    build_redirect_response,
    evaluate_guard,
)
from hyperdjango.guard.principals import check_principal  # noqa: E402
from hyperdjango.guard.types import GuardContext, GuardSpec  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

_RESPONSE = immortal(Response(body=b"ok", status=200))

#: One spec for every shape, with no requirement in it: the evaluator still
#: checks the principal and builds the context, and nothing a requirement does
#: is in any curve.
_SPEC = GuardSpec(requirements=())

Handler = Callable[[Request], Coroutine[None, None, Response]]


async def _handler(request: Request) -> Response:
    return _RESPONSE


def _closure(spec: GuardSpec, func: Handler) -> Handler:
    """The decorator as it was: two free variables read per call."""

    async def wrapper(request: Request, *args: str, **kwargs: str) -> Response:
        try:
            ctx = await evaluate_guard(request, spec)
        except _RedirectDenial as exc:
            return build_redirect_response(exc)
        request.guard = ctx
        return await func(request, *args, **kwargs)

    return wrapper


@dataclass(slots=True, frozen=True)
class _Record:
    """What the bound-method shape binds: the spec and the handler."""

    spec: GuardSpec
    func: Handler

    async def dispatch(self, request: Request, *args: str, **kwargs: str) -> Response:
        try:
            ctx = await evaluate_guard(request, self.spec)
        except _RedirectDenial as exc:
            return build_redirect_response(exc)
        request.guard = ctx
        return await self.func(request, *args, **kwargs)


_CLOSURE = _closure(_SPEC, _handler)
_CLOSURE_PINNED = immortal(_closure(immortal(_SPEC), immortal(_handler)))
_INSTANCE_PINNED = immortal(GuardedHandler(_SPEC, _handler))
_BOUND_METHOD = immortal(immortal(_Record(_SPEC, _handler)).dispatch)


async def _evaluate_only(request: Request) -> Response:
    """The evaluator on the empty spec and nothing else: what every shape adds
    to its own reads."""
    await evaluate_guard(request, _SPEC)
    return _RESPONSE


async def _principal_only(request: Request) -> Response:
    """The evaluator's first step alone: the principal type check."""
    check_principal(request.user)
    return _RESPONSE


async def _context_only(request: Request) -> Response:
    """The evaluator's second step alone: the context every request builds."""
    GuardContext()
    return _RESPONSE


SHAPES: dict[str, Handler] = {
    "principal_only": _principal_only,
    "context_only": _context_only,
    "closure": _CLOSURE,
    "closure_pinned": _CLOSURE_PINNED,
    "instance_pinned": _INSTANCE_PINNED,
    "bound_method": _BOUND_METHOD,
    "evaluate_only": _evaluate_only,
    "handler_only": _handler,
}


def _maker(handler: Handler) -> Callable[[int], Callable[[int], None]]:
    def make(index: int) -> Callable[[int], None]:
        request = org_request(
            SessionUser({"id": index + 1, "username": own_str("bench-user")})
        )
        call = handler
        drive = drive_ready_coroutine

        def work(_i: int) -> None:
            drive(call(request))

        return work

    return make


@dataclass(frozen=True, slots=True)
class ShapeCurve:
    shape: str
    ops_per_sec: dict[int, float]
    speedup: dict[int, float]
    share_of_control: dict[int, float]


@dataclass(frozen=True, slots=True)
class ShapeReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[ShapeCurve, ...]


def _curve(name: str, result: ScalingResult, control: dict[int, float]) -> ShapeCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    speedup = {n: result.speedup_at(n) for n in ops}
    return ShapeCurve(
        shape=name,
        ops_per_sec=ops,
        speedup=speedup,
        share_of_control={
            n: (speedup[n] / control[n] * 100.0) if control[n] else 0.0 for n in ops
        },
    )


def measure(label: str, seconds: float) -> ShapeReport:
    control = measure_control(THREADS, seconds)
    control_speedup = {n: control.speedup_at(n) for n in THREADS}
    curves = tuple(
        _curve(
            name,
            measure_scaling(_maker(handler), THREADS, seconds, label=name),
            control_speedup,
        )
        for name, handler in SHAPES.items()
    )
    return ShapeReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup=control_speedup,
        curves=curves,
    )


def _print(report: ShapeReport) -> None:
    print(f"@guard handler shape scaling — {report.label}")
    print(
        "  control (no shared state): "
        + "  ".join(f"{n}:{report.control_speedup[n]:.2f}x" for n in report.threads)
    )
    for curve in report.curves:
        print(f"  {curve.shape}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} ops/s"
                f"  {curve.speedup[n]:>5.2f}x  {curve.share_of_control[n]:>4.0f}%"
                " of control"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args()
    report = measure(args.label, args.seconds)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"guard_wrapper_shape_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
