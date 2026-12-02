"""
The Python bounds scanner follows a request-derived value one call hop.

# hyper-test: unit

Run: uv run hyper-test bounds_cross_function_taint

The scanner decided a value was the client's by looking at the function it was
sitting in: a parameter named `request`, an attribute read off one. So a
handler that parsed ids out of a form and handed them to a helper left the
helper looking like it was working on numbers this process chose. Every bound
missing inside that helper was invisible, and one ordinary refactoring — move
the loop into a method, pass it the list — was enough to put a site out of the
scanner's sight without changing what a client could send. That is the shape
that hid an unbounded admin row id: the ids were bounded at the entry only
after the gap was found by hand.

Taint now crosses the call: a parameter some reachable caller fills with a
request-derived argument is tainted inside the callee, at a depth of one hop.
Resolution is narrower than the exposure walk's on purpose — `self.f(...)`
prefers the calling class's `f` — because over-approximating REACH costs an
extra audit while over-approximating a VALUE renames every unrelated parameter
in a file after the one a client filled.

What this proves, on outcomes:
  - the position of an argument in a CALL becomes the NAME of the parameter in
    the callee, with the bound-method receiver accounted for and a keyword
    argument placed by name;
  - on the real package, a parameter that is nothing but a client header —
    `resolve_client_ip`'s `forwarded_for`, `split_directive_names`'s `value` —
    is tainted, which it was not before;
  - the one-hop scan is REPORTED as its own count rather than folded into a
    number that would look unchanged.

Reverting the inherited seeding leaves the taint map empty and fails this.

Peak RSS from the run JSON: 0.0 MB over 0 samples — it parses the package and
holds AST-derived names, one file at a time.
"""

import sys
import tempfile
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_python_bounds import (  # noqa: E402
    BOUND_RECEIVERS,
    TAINT_HOPS,
    PyFunction,
    TaintFlow,
    _parameter_for,
    _walk_file,
    build_call_graph,
    exposure_by_function,
    inherited_taint,
    one_hop_extra,
    render_one_hop,
)

#: A helper with no request in sight: one parameter, one unbounded split of it.
#: Whether its site is seen is decided entirely by whether the caller's argument
#: was followed into `raw`.
FIXTURE = """
def widen(raw):
    return raw.split(",")
"""

#: The scanner parses the package one file at a time; a 1 GiB ceiling is far
#: above what that holds and far below the host.
SELF_DATA_BUDGET_BYTES = 1024 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)


def _fn(name: str, params: tuple[str, ...]) -> PyFunction:
    return PyFunction(
        path="x.py",
        name=name,
        class_name="",
        callees=frozenset(),
        takes_request=False,
        decorators=frozenset(),
        params=params,
    )


def _flow(position: int, keyword: str = "", method: bool = False) -> TaintFlow:
    return TaintFlow(
        callee="f",
        position=position,
        keyword=keyword,
        method_call=method,
        caller_class="",
    )


def _check_argument_positions_become_parameter_names() -> None:
    """A call's argument index is the callee's parameter, receiver included."""
    plain = _fn("f", ("a", "b", "c"))
    check(
        "the first argument names the first parameter",
        _parameter_for(plain, _flow(0)) == "a",
    )
    check(
        "the third argument names the third parameter",
        _parameter_for(plain, _flow(2)) == "c",
    )
    check(
        "an argument past the signature places nothing",
        _parameter_for(plain, _flow(9)) == "",
        _parameter_for(plain, _flow(9)),
    )

    method = _fn("f", ("self", "row_id", "limit"))
    check(
        "a bound call's first argument skips the receiver",
        _parameter_for(method, _flow(0, method=True)) == "row_id",
        _parameter_for(method, _flow(0, method=True)),
    )
    check(
        "a bound call's second argument lands after the receiver",
        _parameter_for(method, _flow(1, method=True)) == "limit",
        _parameter_for(method, _flow(1, method=True)),
    )
    check(
        "the receiver itself is never tainted as a value",
        _parameter_for(method, _flow(0)) == "",
        _parameter_for(method, _flow(0)),
    )
    for receiver in sorted(BOUND_RECEIVERS):
        holder = _fn("f", (receiver, "value"))
        check(
            f"a call through {receiver} shifts by one",
            _parameter_for(holder, _flow(0, method=True)) == "value",
            _parameter_for(holder, _flow(0, method=True)),
        )

    check(
        "a keyword argument is placed by name",
        _parameter_for(plain, _flow(-1, keyword="b")) == "b",
        _parameter_for(plain, _flow(-1, keyword="b")),
    )
    check(
        "a keyword the callee does not declare places nothing",
        _parameter_for(plain, _flow(-1, keyword="nope")) == "",
        _parameter_for(plain, _flow(-1, keyword="nope")),
    )
    check("the documented depth is one hop", TAINT_HOPS == 1, str(TAINT_HOPS))


#: Parameters that are nothing but a value a client sent, reached only through
#: a caller's argument. Each is a header or a header-derived string; none is
#: named like a request, which is exactly why the scanner could not see them.
EXPECTED_TAINT: tuple[tuple[str, str, str], ...] = (
    ("client_ip.py", "resolve_client_ip", "forwarded_for"),
    ("cachecontrol.py", "split_directive_names", "value"),
    ("telemetry/w3c.py", "parse_traceparent", "header"),
)


def _check_real_package_parameters_are_tainted() -> None:
    """On the real tree, client values reach parameters the scanner now sees."""
    graph = build_call_graph()
    expo = exposure_by_function(graph)
    taint = inherited_taint(graph, expo)
    check(
        "the package has cross-function taint to find at all",
        bool(taint),
        "the taint map is empty",
    )
    total = sum(len(params) for fns in taint.values() for params in fns.values())
    print(f"  one-hop taint: {total} parameter(s) across {len(taint)} file(s)")
    for rel, fn_name, param in EXPECTED_TAINT:
        params = taint.get(rel, {}).get(fn_name, frozenset())
        check(
            f"{rel}::{fn_name} inherits taint on {param}",
            param in params,
            f"tainted parameters: {sorted(params)}",
        )


def _check_the_one_hop_count_is_reported() -> None:
    """The measurement is printed as its own number, not folded into another."""
    extra = one_hop_extra()
    rendered = render_one_hop(extra)
    print(f"  one-hop adds {len(extra)} unsatisfied site(s)")
    check(
        "the one-hop report names itself",
        "one-hop taint" in rendered,
        rendered[:200],
    )
    check(
        "the one-hop report states the count",
        str(len(extra)) in rendered,
        rendered[:200],
    )
    if extra:
        check(
            "the report says the gate does not yet refuse them",
            "NOT yet refused" in rendered,
            rendered[:200],
        )
        for site in extra:
            check(
                f"{site.path}:{site.lineno} is reported unsatisfied",
                not site.satisfied,
                site.render(),
            )
            break


def _check_the_seed_is_what_reveals_the_site() -> None:
    """The same helper, scanned twice: the seed is the whole difference.

    Driven on a fixture rather than on the package so the assertion stays about
    the mechanism. A helper whose parameter nothing has followed into is a
    function operating on process data, and its split is not a finding; the
    same helper, with the caller's request-derived argument followed in, is one
    unbounded collection built from whatever a client sent.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "widen.py"
        path.write_text(FIXTURE, encoding="utf-8")

        without = _walk_file(path, None, None, None)
        with_seed = _walk_file(
            path, None, None, {"widen.py": {"widen": frozenset({"raw"})}}
        )
        check("the fixture parses", without is not None and with_seed is not None)
        if without is None or with_seed is None:
            return
        # The level callback is what turns a site into an exposure, and
        # `_walk_file` supplies "low" when handed no exposure map; the taint is
        # what decides whether the site is RECORDED at all.
        check(
            "without the seed the helper's split is not a site",
            not without.sites,
            f"{[s.render() for s in without.sites]}",
        )
        check(
            "with the seed the helper's split is a site",
            any(s.category == "unbounded_collection" for s in with_seed.sites),
            f"{[s.render() for s in with_seed.sites]}",
        )
        check(
            "the revealed site is unsatisfied — nothing bounds it",
            all(not s.satisfied for s in with_seed.sites),
            f"{[s.render() for s in with_seed.sites]}",
        )
        check(
            "an unrelated seed reveals nothing",
            not _walk_file(
                path, None, None, {"widen.py": {"widen": frozenset({"other"})}}
            ).sites,
            "a parameter the call never filled was treated as tainted",
        )


def main() -> int:
    _check_the_seed_is_what_reveals_the_site()
    _check_argument_positions_become_parameter_names()
    _check_real_package_parameters_are_tainted()
    _check_the_one_hop_count_is_reported()
    return finish()


if __name__ == "__main__":
    run_main(main)
