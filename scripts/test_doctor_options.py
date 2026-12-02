"""Per-run options a doctor plugin's checks read.

A plugin's thresholds belong to the run: the job engine's backlog check warns past
``max_depth`` jobs, and an operator with deeper queues sets it. Before this, a
check saw nothing but the platform's DoctorContext, so the jobs plugin carried its
thresholds in a module ContextVar that only ``hyper jobs doctor`` could set and
plain ``hyper doctor`` always ran on the defaults. What this file holds:

- ``doctor_option(category, name, type=, default=, help=)`` declares an
  option once; a type outside int/float/str/bool, a default of another type
  (``True`` for an int included) and a second declaration of one key are
  refused at declaration;
- ``resolve_options`` gives every declared option its default, parses what a
  run set to the declared type, and refuses an undeclared key (naming the
  declared ones) and a value of the wrong type, by name;
- ``parse_option_arguments`` reads ``category.name=value`` and refuses any
  other shape;
- a check reads ``ctx.option`` / ``ctx.option_int`` ...: the run's value, or
  the declared default for a context built outside ``run_doctor``; the wrong
  typed accessor and an undeclared key raise;
- ``run_doctor(options=)`` hands the values to the checks, and refuses a bad
  option before any check runs;
- ``hyper doctor --opt`` with an undeclared option or a malformed pair exits
  2, the usage-error code, naming it.

Peak RSS: 366 MB (measured; two short doctor subprocesses).

Run: uv run hyper-test doctor_options
"""

# hyper-test: unit

from __future__ import annotations

import os
import subprocess
import sys

from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorOptionError,
    doctor_check,
    doctor_option,
    parse_option_arguments,
    run_doctor,
)
from hyperdjango.doctor._options import resolve_options
from hyperdjango.testkit import check, finish, run_main

CATEGORY = "t23_options"

doctor_option(CATEGORY, "depth", type=int, default=10, help="a depth")
doctor_option(CATEGORY, "ratio", type=float, default=0.5)
doctor_option(CATEGORY, "label", type=str, default="")
doctor_option(CATEGORY, "strict", type=bool, default=False)

#: What the check below saw, per run.
SEEN: list[tuple[int, float, str, bool]] = []


@doctor_check(CATEGORY, "reads", order=10)
def check_reads(ctx: DoctorContext) -> list[CheckResult]:
    SEEN.append(
        (
            ctx.option_int(f"{CATEGORY}.depth"),
            ctx.option_float(f"{CATEGORY}.ratio"),
            ctx.option_str(f"{CATEGORY}.label"),
            ctx.option_bool(f"{CATEGORY}.strict"),
        )
    )
    return [
        CheckResult(
            name="reads",
            category=CATEGORY,
            status=CheckStatus.PASS,
            message=f"depth {ctx.option_int(f'{CATEGORY}.depth')}",
        )
    ]


def _refused(build, kind: type[Exception] = TypeError) -> bool:
    try:
        build()
    except kind:
        return True
    return False


def check_declarations() -> None:
    for what, build in (
        ("a list type", lambda: doctor_option(CATEGORY, "x1", type=list, default=[])),
        (
            "a str default for an int",
            lambda: doctor_option(CATEGORY, "x2", type=int, default="1"),
        ),
        (
            "a bool default for an int",
            lambda: doctor_option(CATEGORY, "x3", type=int, default=True),
        ),
    ):
        check(f"declaration refused: {what}", _refused(build), "accepted")
    check(
        "a second declaration of one key is refused",
        _refused(
            lambda: doctor_option(CATEGORY, "depth", type=int, default=1), ValueError
        ),
        "accepted",
    )


def check_resolution() -> None:
    values = resolve_options({})
    check(
        "every declared option starts at its default",
        values[f"{CATEGORY}.depth"] == 10
        and values[f"{CATEGORY}.ratio"] == 0.5
        and values[f"{CATEGORY}.label"] == ""
        and values[f"{CATEGORY}.strict"] is False,
        f"{values!r}",
    )
    values = resolve_options(
        {
            f"{CATEGORY}.depth": "-3",
            f"{CATEGORY}.ratio": "2.25",
            f"{CATEGORY}.label": "a=b",
            f"{CATEGORY}.strict": "true",
        }
    )
    check(
        "what a run set is parsed to the declared type",
        values[f"{CATEGORY}.depth"] == -3
        and values[f"{CATEGORY}.ratio"] == 2.25
        and values[f"{CATEGORY}.label"] == "a=b"
        and values[f"{CATEGORY}.strict"] is True,
        f"{values!r}",
    )
    try:
        resolve_options({f"{CATEGORY}.dpeth": "1"})
        message = ""
    except DoctorOptionError as exc:
        message = str(exc)
    check(
        "an undeclared key is refused, naming the declared ones",
        f"{CATEGORY}.dpeth" in message and f"{CATEGORY}.depth" in message,
        message,
    )
    for raw in ("ten", "1.5", "", " 3"):
        check(
            f"an int option refuses {raw!r}",
            _refused(
                lambda raw=raw: resolve_options({f"{CATEGORY}.depth": raw}),
                DoctorOptionError,
            ),
            "accepted",
        )
    check(
        "a bool option refuses a non-boolean word",
        _refused(
            lambda: resolve_options({f"{CATEGORY}.strict": "maybe"}), DoctorOptionError
        ),
        "accepted",
    )


def check_arguments() -> None:
    check(
        "--opt pairs are read as category.name=value",
        parse_option_arguments(["a.b=1", "a.c=x=y", "a.d="])
        == {"a.b": "1", "a.c": "x=y", "a.d": ""},
        "",
    )
    for bad in ("a.b", "ab=1", "=1", ".b=1", "a.=1"):
        check(
            f"--opt {bad!r} is refused",
            _refused(lambda bad=bad: parse_option_arguments([bad]), DoctorOptionError),
            "accepted",
        )


def check_context() -> None:
    bare = DoctorContext()
    check(
        "a context built outside run_doctor reads the declared defaults",
        bare.option_int(f"{CATEGORY}.depth") == 10
        and bare.option(f"{CATEGORY}.label") == "",
        "",
    )
    check(
        "the wrong typed accessor raises",
        _refused(lambda: bare.option_str(f"{CATEGORY}.depth")),
        "accepted",
    )
    check(
        "an undeclared key raises",
        _refused(lambda: bare.option("nobody.declared"), KeyError),
        "accepted",
    )


def check_run() -> None:
    SEEN.clear()
    report = run_doctor(
        skip_db=True,
        output_format="json",
        category_filter=CATEGORY,
        options={f"{CATEGORY}.depth": "42", f"{CATEGORY}.strict": "yes"},
    )
    messages = [r.message for c in report.categories for r in c.checks]
    check(
        "run_doctor(options=) hands the run's values to the checks",
        SEEN == [(42, 0.5, "", True)] and "depth 42" in messages,
        f"{SEEN!r} {messages!r}",
    )
    SEEN.clear()
    check(
        "run_doctor refuses a bad option before any check runs",
        _refused(
            lambda: run_doctor(
                skip_db=True,
                output_format="json",
                category_filter=CATEGORY,
                options={f"{CATEGORY}.depth": "deep"},
            ),
            DoctorOptionError,
        )
        and SEEN == [],
        f"{SEEN!r}",
    )


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "doctor",
            "--no-db",
            "--category",
            "build",
            *args,
        ],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=180,
    )


def check_cli() -> None:
    proc = _cli("--opt", "nobody.declared=1")
    check(
        "hyper doctor --opt with an undeclared option exits 2, naming it",
        proc.returncode == 2 and "nobody.declared" in proc.stdout + proc.stderr,
        f"{proc.returncode} {proc.stderr[-400:]}",
    )
    proc = _cli("--opt", "malformed")
    check(
        "hyper doctor --opt with a malformed pair exits 2",
        proc.returncode == 2 and "category.name=value" in proc.stdout + proc.stderr,
        f"{proc.returncode} {proc.stderr[-400:]}",
    )


def main() -> bool:
    check_declarations()
    check_resolution()
    check_arguments()
    check_context()
    check_run()
    check_cli()
    return finish()


if __name__ == "__main__":
    run_main(main)
