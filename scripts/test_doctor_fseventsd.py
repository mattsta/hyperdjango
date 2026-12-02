"""
`hyper doctor` warns before macOS's filesystem-event daemon takes the host down.

# hyper-test: unit

Run: uv run hyper-test doctor_fseventsd

macOS `fseventsd` records every filesystem event on every mounted volume and
keeps the history in memory. The memory system compresses it; nothing reclaims
it while the daemon lives. A machine running this project's test suite is a
heavy churn source — each full run creates and drops hundreds of PostgreSQL
databases, each a directory of some three hundred files inside the data
directory the daemon watches — and dozens of runs a day across several
checkouts is hundreds of thousands of events a day.

Nothing on macOS reports that number where anyone would see it. The observed
end state on one machine after seven weeks was fseventsd holding 56 GB
compressed, the swap file at 57 of 58 GB, and the host one allocation from the
64 GB at which it dies; the operator recovered it by killing PostgreSQL by
hand. The remedy costs nothing — restart the daemon — but only if the number is
seen first.

These checks drive the verdict with injected `top` output rather than the
host's own, so the WARN threshold, the restart hint, the unit arithmetic and
the non-macOS skip are all exercised on any machine, including a Linux CI
runner where the daemon does not exist. They assert on the verdict a reader
gets: which status, which number, and which command they are told to run. One
check then runs the real thing against this host to prove the wiring.
"""

from unittest.mock import patch

from hyperdjango.conf import DEFAULTS
from hyperdjango.doctor._checks_perf import (
    FSEVENTSD_RESTART_HINT,
    FseventsdFootprint,
    check_fseventsd,
    evaluate_fseventsd,
    parse_fseventsd_footprint,
    parse_top_size_mb,
)
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.testkit import check, finish, run_main

#: A `top -l 1 -stats pid,cmprs,command` sample, header and all, with the
#: daemon holding 56 GB — the footprint actually observed on the machine this
#: check was written for.
_TOP_HOARDING = """Processes: 1123 total, 5 running, 1118 sleeping, 6822 threads
2026/09/15 11:45:44
Load Avg: 4.59, 6.03, 10.14
PhysMem: 54G used (8005M wired, 7434M compressor), 9264M unused.

PID    CMPRS COMMAND
8424   56G   fseventsd
912    1234M mds_stores
70112  0B    top
"""

_TOP_QUIET = """PID    CMPRS COMMAND
8424   12M   fseventsd
912    1234M mds_stores
"""

#: A process that merely MENTIONS the daemon. Matching on a substring of the
#: line would report its memory as the daemon's and send a reader to restart
#: something that was never the problem.
_TOP_IMPOSTOR = """PID    CMPRS COMMAND
4242   40G   tail -f /var/log/fseventsd
"""

_TOP_ABSENT = """PID    CMPRS COMMAND
912    1234M mds_stores
"""

#: A CMPRS column in a format this parser does not know.
_TOP_UNREADABLE = """PID    CMPRS COMMAND
8424   n/a   fseventsd
"""


def _check_unit_arithmetic() -> None:
    for field, expected in (
        ("0B", 0.0),
        ("512K", 0.5),
        ("4096M", 4096.0),
        ("56G", 57344.0),
        ("1.5G", 1536.0),
        ("2T", 2097152.0),
    ):
        got = parse_top_size_mb(field)
        check(
            f"{field} is {expected:.1f} MB",
            abs(got - expected) < 0.001,
            f"got {got}",
        )
    check(
        "an unreadable field is negative, not zero",
        parse_top_size_mb("n/a") < 0,
        f"got {parse_top_size_mb('n/a')}",
    )


def _check_parsing() -> None:
    hoarding = parse_fseventsd_footprint(_TOP_HOARDING)
    check("the daemon's row is found", hoarding.found)
    check("its pid is read", hoarding.pid == 8424, f"got {hoarding.pid}")
    check(
        "its 56G is read as 57344 MB",
        abs(hoarding.compressed_mb - 57344.0) < 0.001,
        f"got {hoarding.compressed_mb}",
    )
    check("the raw field is kept", hoarding.raw == "56G", f"got {hoarding.raw!r}")

    impostor = parse_fseventsd_footprint(_TOP_IMPOSTOR)
    check(
        "a process merely naming fseventsd is not the daemon",
        not impostor.found,
        f"matched pid {impostor.pid} holding {impostor.raw!r}",
    )
    check(
        "the daemon missing from the sample is reported as missing",
        not parse_fseventsd_footprint(_TOP_ABSENT).found,
    )


def _check_verdicts() -> None:
    hoarding = evaluate_fseventsd(
        parse_fseventsd_footprint(_TOP_HOARDING), threshold_mb=4096, system="Darwin"
    )
    check(
        "56 GB over a 4 GB threshold warns",
        hoarding.status == CheckStatus.WARN,
        f"got {hoarding.status}",
    )
    check(
        "the warning states the footprint in GB",
        "56.0 GB" in hoarding.message,
        f"got {hoarding.message!r}",
    )
    check(
        "the warning names the pid to restart",
        "8424" in hoarding.message,
        f"got {hoarding.message!r}",
    )
    check(
        "the warning hands over the restart command",
        hoarding.hint == FSEVENTSD_RESTART_HINT,
        f"got {hoarding.hint!r}",
    )
    check(
        "the warning says which setting set the threshold",
        "DOCTOR_FSEVENTSD_WARN_MB" in hoarding.detail,
        f"got {hoarding.detail!r}",
    )
    check(
        "the footprint is published as a metric",
        hoarding.metric_value == "57344",
        f"got {hoarding.metric_value!r}",
    )

    quiet = evaluate_fseventsd(
        parse_fseventsd_footprint(_TOP_QUIET), threshold_mb=4096, system="Darwin"
    )
    check(
        "12 MB under the threshold passes",
        quiet.status == CheckStatus.PASS,
        f"got {quiet.status}",
    )
    check(
        "a passing check offers no restart command",
        quiet.hint == "",
        f"got {quiet.hint!r}",
    )

    # The threshold is the whole knob: the same sample must flip with it.
    flipped = evaluate_fseventsd(
        parse_fseventsd_footprint(_TOP_QUIET), threshold_mb=1, system="Darwin"
    )
    check(
        "the same sample warns under a lower threshold",
        flipped.status == CheckStatus.WARN,
        f"got {flipped.status}",
    )

    elsewhere = evaluate_fseventsd(
        parse_fseventsd_footprint(_TOP_HOARDING), threshold_mb=1, system="Linux"
    )
    check(
        "a non-macOS host skips",
        elsewhere.status == CheckStatus.SKIP,
        f"got {elsewhere.status}",
    )
    check(
        "and says why it skipped",
        "macOS" in elsewhere.message and "Linux" in elsewhere.message,
        f"got {elsewhere.message!r}",
    )

    unreadable = evaluate_fseventsd(
        parse_fseventsd_footprint(_TOP_UNREADABLE), threshold_mb=1, system="Darwin"
    )
    check(
        "an unreadable CMPRS column skips instead of reporting zero",
        unreadable.status == CheckStatus.SKIP,
        f"got {unreadable.status}: {unreadable.message!r}",
    )
    check(
        "and quotes what it could not read",
        "n/a" in unreadable.message,
        f"got {unreadable.message!r}",
    )

    missing = evaluate_fseventsd(
        FseventsdFootprint(found=False, pid=0, compressed_mb=0.0, raw=""),
        threshold_mb=1,
        system="Darwin",
    )
    check(
        "a daemon that is not running skips",
        missing.status == CheckStatus.SKIP,
        f"got {missing.status}",
    )


def _check_setting_drives_the_threshold() -> None:
    """The registered check reads DOCTOR_FSEVENTSD_WARN_MB, not a literal."""
    ctx = DoctorContext(database_url="", verbose=False, skip_db=True)
    with (
        patch.dict(DEFAULTS, {"DOCTOR_FSEVENTSD_WARN_MB": 1}),
        # The check reads the setting only where the daemon exists; on any
        # host this asks what it does on macOS.
        patch("hyperdjango.doctor._checks_perf.platform.system", return_value="Darwin"),
        patch(
            "hyperdjango.doctor._checks_perf.read_top_sample",
            return_value=_TOP_QUIET,
        ),
    ):
        results = check_fseventsd(ctx)
    check("the check returns one result", len(results) == 1, f"got {len(results)}")
    if len(results) != 1:
        return
    result = results[0]
    check(
        "a 1 MB threshold turns the quiet sample into a warning",
        result.status == CheckStatus.WARN,
        f"got {result.status}: {result.message!r}",
    )
    check(
        "the threshold in the detail is the one that was set",
        "threshold 1 MB" in result.detail,
        f"got {result.detail!r}",
    )

    with (
        patch.dict(DEFAULTS, {"DOCTOR_FSEVENTSD_WARN_MB": 65536}),
        # The check reads the setting only where the daemon exists; on any
        # host this asks what it does on macOS.
        patch("hyperdjango.doctor._checks_perf.platform.system", return_value="Darwin"),
        patch(
            "hyperdjango.doctor._checks_perf.read_top_sample",
            return_value=_TOP_HOARDING,
        ),
    ):
        relaxed = check_fseventsd(ctx)[0]
    check(
        "a 64 GB threshold leaves the 56 GB sample passing",
        relaxed.status == CheckStatus.PASS,
        f"got {relaxed.status}: {relaxed.message!r}",
    )


def _check_registered_on_this_host() -> None:
    """The real check, against the real machine, is wired and never crashes."""
    results = check_fseventsd(
        DoctorContext(database_url="", verbose=False, skip_db=True)
    )
    check("one result on this host", len(results) == 1, f"got {len(results)}")
    if len(results) != 1:
        return
    result = results[0]
    check("it is the perf/fseventsd check", result.category == "perf")
    check("named fseventsd", result.name == "fseventsd", f"got {result.name!r}")
    check(
        "a diagnostic never reports itself as a failure",
        result.status != CheckStatus.FAIL,
        f"got {result.status}: {result.message!r}",
    )


def main() -> bool:
    _check_unit_arithmetic()
    _check_parsing()
    _check_verdicts()
    _check_setting_drives_the_threshold()
    _check_registered_on_this_host()
    return finish()


if __name__ == "__main__":
    run_main(main)
