"""Reading a running server's scrape — once per doctor run, for any category.

Some of what an operator needs to know is not in a settings file: whether this
process installed an audit log, a request logger, a CSRF middleware. Those are
facts about the middleware stack an application composed, and the doctor's own
process never composes it. The application publishes each as a metric at
startup and the doctor reads it back from the running server's Prometheus
exposition.

The probe lives here rather than in one category's check file because the
category that needs an answer is not always the category that asked first: the
doctor runs security before observability, so a security check reading a scrape
fetched by an observability check would have found nothing and reported SKIP
forever. :func:`ensure_scrape` fetches at most once per run, whichever check
asks first, and caches on the run's context.

A doctor run on a machine with no server up is the normal case, not a failure:
nothing listening leaves the context empty and every caller reports SKIP with
the reason, rather than inventing a verdict it could not reach.
"""

import http.client

from hyperdjango.conf import get_setting, scrape_authorization, scrape_token
from hyperdjango.doctor._registry import DoctorContext

#: How long the probe waits to CONNECT. A refused port fails at once; this
#: bounds a port that swallows the SYN, short enough that an unreachable port
#: does not stall the whole run.
METRICS_CONNECT_TIMEOUT_SECONDS = 0.5
#: How long a server that ACCEPTED the connection has to answer the scrape. A
#: different question from the connect: a server rendering a large exposition
#: on a loaded host can take longer than half a second, and one that took
#: longer was reported "no server listening" -- a verdict about a server that
#: was there. Past this bound the doctor says the server is too slow to
#: scrape, which is what a scraper would find.
METRICS_RESPONSE_TIMEOUT_SECONDS = 10.0


class ScrapeUnanswered(Exception):
    """A server accepted the scrape's connection and did not answer it within
    :data:`METRICS_RESPONSE_TIMEOUT_SECONDS`; the message says so."""


#: How much of a non-exposition response is quoted back to the operator. Enough
#: to recognise what answered, bounded because it is an arbitrary body from
#: whatever process holds the port.
STATUS_LINE_MAX_CHARS = 200


def probe_metrics(
    path: str = "/metrics", *, authorized: bool = True
) -> tuple[int, str] | None:
    """GET the scrape from a locally running server.

    Returns (status, body), or None when nothing is listening. With a
    ``TELEMETRY_SCRAPE_TOKEN`` configured the GET presents it, as a scraper
    does (``hyperdjango.telemetry.scrape``; the form is ``conf``'s, so this
    module stays importable without the native extension): a token-gated ``/metrics`` is
    read, not reported missing. ``authorized=False`` presents nothing: what
    an anonymous client is answered.
    """
    host = str(get_setting("HOST") or "127.0.0.1")
    # A server bound to every interface is reachable on the loopback one, and
    # 0.0.0.0 is not a connectable address on every platform.
    if host in {"0.0.0.0", "::", ""}:
        host = "127.0.0.1"
    port = int(get_setting("PORT") or 0)
    if port <= 0:
        return None
    conn = http.client.HTTPConnection(
        host, port, timeout=METRICS_CONNECT_TIMEOUT_SECONDS
    )
    try:
        conn.connect()
    except OSError:
        conn.close()
        return None
    try:
        sock = conn.sock
        if sock is None:
            return None
        sock.settimeout(METRICS_RESPONSE_TIMEOUT_SECONDS)
        token = scrape_token() if authorized else ""
        conn.request(
            "GET",
            path,
            headers={"Authorization": scrape_authorization(token)} if token else {},
        )
        response = conn.getresponse()
        body = response.read().decode("utf-8", "replace")
        status = response.status
    except TimeoutError as exc:
        raise ScrapeUnanswered(
            f"{host}:{port} accepted the connection but did not answer {path} "
            f"within {METRICS_RESPONSE_TIMEOUT_SECONDS:g}s"
        ) from exc
    except OSError, http.client.HTTPException:
        return None
    finally:
        conn.close()
    return status, body


def ensure_scrape(ctx: DoctorContext) -> None:
    """Fetch the scrape onto ``ctx`` if no check has done so yet.

    ``metrics_status`` is the probed-already marker as well as the status: it
    is 0 exactly when no response has been read, either because nothing was
    listening or because nothing has asked yet, and a second probe of a dead
    port costs one refused connection.

    Only a 200 body is an exposition. Any other response — a 404 page from an
    unrelated process that happens to hold the configured port, a 503 from a
    stale exporter, a proxy's error page — used to be stored as
    ``metrics_text``, and every later check then read it as facts about "the
    running server": a JSON 404 body carries none of the gauges, so three
    checks explained that the operator's server "predates the gauge" about a
    process that was not theirs. The status is kept whatever it was, the body
    only when it is an exposition, and the first line of anything else is kept
    separately for a check that wants to quote what answered.

    The probe is gated on telemetry being enabled, the same condition
    ``observability/metrics_endpoint`` applies: with telemetry off there is no
    exposition to fetch, and probing anyway is how a scrape was read in a run
    that had already reported "telemetry disabled — nothing to scrape".
    """
    if ctx.metrics_status != 0:
        return
    if not get_setting("TELEMETRY_ENABLED"):
        return
    try:
        probe = probe_metrics()
    except ScrapeUnanswered as exc:
        ctx.metrics_unanswered = str(exc)
        return
    if probe is None:
        return
    status, body = probe
    ctx.metrics_status = status
    if status == 200:
        ctx.metrics_text = body
        return
    first_line = body.splitlines()[0] if body else ""
    ctx.metrics_status_line = first_line[:STATUS_LINE_MAX_CHARS]


def no_scrape_reason(ctx: DoctorContext) -> str:
    """Why this run has no exposition, for the checks that needed one.

    One sentence in terms the operator can act on: nothing was asked, nothing
    answered, or something answered with what is not an exposition.
    """
    if not get_setting("TELEMETRY_ENABLED"):
        return "TELEMETRY_ENABLED is off, so no server was probed for an exposition."
    if ctx.metrics_unanswered:
        return (
            f"A server is listening but too slow to scrape: {ctx.metrics_unanswered}."
        )
    if ctx.metrics_status == 0:
        return "Nothing answered /metrics on the configured host and port."
    quoted = (
        f" It answered: {ctx.metrics_status_line}" if ctx.metrics_status_line else ""
    )
    return (
        f"/metrics answered {ctx.metrics_status}, which is not a Prometheus "
        f"exposition — the process holding that port may not be this "
        f"application.{quoted}"
    )


def series_value(text: str, name: str) -> float | None:
    """One unlabelled series' value from an exposition body, or None."""
    prefix = name + " "
    for line in text.splitlines():
        if line.startswith(prefix):
            try:
                return float(line[len(prefix) :])
            except ValueError:
                return None
    return None


def labelled_series_values(text: str, name: str, label: str) -> dict[str, float]:
    """Every sample of a single-label family, as ``{label value: value}``.

    Order-independent by construction: the exposition orders labels by
    registration, which is not something a reader should have to know.
    """
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line.startswith(name + "{"):
            continue
        head, _, value_text = line.rpartition(" ")
        if not head.endswith("}"):
            continue
        body = head[len(name) + 1 : -1]
        for pair in body.split(","):
            key, _, raw = pair.partition("=")
            if key.strip() != label:
                continue
            try:
                out[raw.strip().strip('"')] = float(value_text)
            except ValueError:
                continue
    return out
