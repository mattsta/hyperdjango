"""Whether a process installed its security middlewares is answerable again.

What was wrong. A system check inspected a live application's middleware chain
for security headers and CSRF and warned when either was missing. It was
deleted along with the check framework it belonged to, because the framework
had no caller and every one of its other checks had a running `hyper doctor`
twin. That one had no twin, and the doctor has no application object to
inspect — it runs in its own process, which composes no middleware stack — so
the question stopped having an asker. Nothing warned about a deployment serving
cookie-authenticated writes with no CSRF protection.

Why the answer has to come from the running process. An application composes
its stack in code, at startup, conditionally: there is no setting to read, and
two deployments of the same source can differ. The platform already answers two
questions of exactly this shape — whether an audit log and a request logger
were installed — by publishing a gauge from the shared startup sequence and
having the doctor read it back from the running server's own scrape. This is
the third.

What this proves:

  * an application that installs security headers, CSRF and CORS publishes
    `hyperdjango_security_middleware_configured` as 1 for each kind, and one
    that installs none publishes 0 for each — driven through `_startup()`, the
    sequence both serving paths run, not through the publisher alone;
  * a subclass of one of them counts as that protection;
  * the doctor's `security/middleware` check reads those samples out of a
    scrape: PASS when all three are present, WARN naming exactly what is
    absent, SKIP when no server answered and SKIP when the scrape carries no
    such gauge;
  * the scrape is fetched at most once per doctor run, whichever category asks
    first — the security category runs BEFORE observability, which is why this
    check could not read a scrape the observability category had fetched.

Reverting the publication leaves the gauge absent and the doctor SKIPping;
reverting the check leaves nothing to ask.
"""

# hyper-test: unit

import asyncio

from hyperdjango import HyperApp
from hyperdjango.doctor._checks_security import check_security_middleware
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.doctor._scrape import ensure_scrape, labelled_series_values
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    CSRFMiddleware,
    SecurityHeadersMiddleware,
    publish_security_middleware_presence,
)
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.testkit import check, finish, run_main

SERIES = "hyperdjango_security_middleware_configured"
KINDS = ("security_headers", "csrf", "cors")


class HardenedHeaders(SecurityHeadersMiddleware):
    """An application's own specialization of a shipped middleware."""


def _scrape_text() -> str:
    return _tel_metrics.collect_prometheus_text().decode("utf-8")


def _published() -> dict[str, float]:
    return labelled_series_values(_scrape_text(), SERIES, "kind")


def check_a_full_stack_publishes_every_kind() -> None:
    app = HyperApp(title="hardened")
    app.use(SecurityHeadersMiddleware())
    app.use(CORSMiddleware(origins=["https://allowed.example"]))
    app.use(CSRFMiddleware(secret="a" * 32))

    asyncio.run(app.startup())
    samples = _published()
    for kind in KINDS:
        check(
            f"a stack with all three publishes {kind}=1",
            samples.get(kind) == 1.0,
            f"got {samples.get(kind)!r}",
        )


def check_a_bare_stack_publishes_zero() -> None:
    app = HyperApp(title="bare")
    asyncio.run(app.startup())
    samples = _published()
    for kind in KINDS:
        check(
            f"a stack with none publishes {kind}=0",
            samples.get(kind) == 0.0,
            f"got {samples.get(kind)!r}",
        )


def check_a_subclass_counts_as_its_protection() -> None:
    published = publish_security_middleware_presence([HardenedHeaders()])
    check(
        "a subclass of SecurityHeadersMiddleware counts as security headers",
        published["security_headers"],
        f"got {published!r}",
    )
    check(
        "and does not claim the other two",
        not published["csrf"] and not published["cors"],
        f"got {published!r}",
    )


def _scrape_with(**values: int) -> str:
    lines = [f"# TYPE {SERIES} gauge"]
    lines += [f'{SERIES}{{kind="{kind}"}} {value}' for kind, value in values.items()]
    return "\n".join(lines) + "\n"


def check_the_doctor_reads_the_scrape() -> None:
    ctx = DoctorContext(
        metrics_status=200,
        metrics_text=_scrape_with(security_headers=1, csrf=1, cors=1),
    )
    result = check_security_middleware(ctx)[0]
    check(
        "all three installed is a PASS",
        result.status is CheckStatus.PASS,
        f"{result.status} {result.message!r}",
    )

    ctx = DoctorContext(
        metrics_status=200,
        metrics_text=_scrape_with(security_headers=1, csrf=0, cors=1),
    )
    result = check_security_middleware(ctx)[0]
    check(
        "a missing CSRF is a WARN",
        result.status is CheckStatus.WARN,
        f"{result.status} {result.message!r}",
    )
    check(
        "and the warning names CSRF",
        "CSRF" in result.message,
        f"message={result.message!r}",
    )
    check(
        "and does not name what IS installed",
        "security headers" not in result.message and "CORS" not in result.message,
        f"message={result.message!r}",
    )
    check(
        "and says what its absence costs",
        "forgeable" in result.detail,
        f"detail={result.detail!r}",
    )

    # Nothing listening: a doctor run with no server up must not invent a
    # verdict. PORT 0 makes the probe give up without touching the network.
    ctx = DoctorContext()
    result = check_security_middleware(ctx)[0]
    check(
        "no scrape is a SKIP, not a verdict",
        result.status is CheckStatus.SKIP,
        f"{result.status} {result.message!r}",
    )

    # A server that answers but carries no such gauge — an older build.
    ctx = DoctorContext(
        metrics_status=200, metrics_text="# TYPE other gauge\nother 1\n"
    )
    result = check_security_middleware(ctx)[0]
    check(
        "a scrape without the gauge is a SKIP",
        result.status is CheckStatus.SKIP,
        f"{result.status} {result.message!r}",
    )


def check_the_scrape_is_fetched_once_per_run() -> None:
    """Whichever category asks first, the rest read what it fetched.

    The doctor runs security before observability, so a scrape fetched only by
    the observability category is one a security check can never see.
    """
    ctx = DoctorContext(metrics_status=200, metrics_text="already fetched\n")
    ensure_scrape(ctx)
    check(
        "an already-fetched scrape is not fetched again",
        ctx.metrics_text == "already fetched\n",
        f"got {ctx.metrics_text!r}",
    )


def main() -> bool:
    _tel_metrics.enable()
    try:
        check_a_full_stack_publishes_every_kind()
        check_a_bare_stack_publishes_zero()
        check_a_subclass_counts_as_its_protection()
    finally:
        _tel_metrics.disable()
    check_the_doctor_reads_the_scrape()
    check_the_scrape_is_fetched_once_per_run()
    return finish()


if __name__ == "__main__":
    run_main(main)
