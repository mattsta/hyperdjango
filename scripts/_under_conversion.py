"""Code copied in whole and being converted in place: which gates it is
still exempt from, and why.

A mature codebase brought into the platform (PyJobby, internal plan JobsPlan)
is copied as it is and then converted to the platform's practices one step
at a time, its own tests green after each. On the day it lands it breaks many
of the platform's gates: they encode the practices the conversion has not
reached yet. Rather than weakening any gate, ONE table here names each copied
directory, each gate it is still exempt from, and the conversion row that
ends the exemption. A gate asks :func:`exempt` while it walks the tree.

The table only shrinks. When a conversion row lands, its gates leave the
table in the same commit, and from then on the directory is held to them
like any other code. ``tests/test_conversion_exemptions.py`` keeps the
entries honest: every gate named must exist, and every directory must exist.
"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

# directory (relative to the repo root) → gate (its tests/ file stem, or a
# scripts/ test stem) → the conversion row that clears it.
UNDER_CONVERSION: frozendict[str, frozendict[str, str]] = frozendict(
    {
        # The service's code is held to these since P0b registered it; its
        # TEST tree (other services keep theirs in scripts/) names example
        # database URLs as inputs -- redaction, bench targets, an unreachable
        # host. Since P3-web the service's web code is held to the markup and
        # row-id gates too; its tests still build EXPECTED markup with
        # f-strings to compare rendered pages against, and name out-of-range
        # ids (2**63, 2**31) as the hostile inputs the bounds must refuse.
        "services/pyjobby/pyjobby_tests": frozendict(
            {
                "test_no_fstring_markup_in_services": "JobsPlan P3 (expected-markup fixtures in assertions, not rendered output)",
                "test_services_input_ids_are_bounded": "JobsPlan P3 (out-of-range ids as hostile test inputs, not ceilings)",
                "test_services_no_shared_db_fallback": "JobsPlan P0b (test inputs, not a locator the service falls back to)",
                "test_no_json_text_columns": "JobsPlan P3 (click CLI tests parse CliRunner stdout, a str by protocol; rewritten onto hyper commands)",
                "test_wall_clock_through_the_platform": "JobsPlan P3 (test inputs built on real time, as tests/ and scripts/ are; the engine they drive reads the platform clock)",
                "test_instants_on_their_judges_clock": "JobsPlan P3 (explicit run_at / next_run_at test inputs built on real time, the database's own host clock; the engine computes every instant it judges on the database)",
                "test_cron_through_the_platform": "JobsPlan P3 (test_cron_semantics pins croniter's own column layout, the library the platform cron wraps)",
                "test_calendar_steps_through_civil": "JobsPlan P3 (tests truncate fixed test instants to build expected cron ticks)",
                "test_instants_named_at": "JobsPlan P3 (test-local monotonic stopwatches named *_at, never served)",
                "test_zone_names_through_civil": "JobsPlan P3 (test_cron_semantics builds zones to compare croniter's DST answers against, test inputs only)",
            }
        ),
    }
)


def exempt(path: pathlib.Path, gate: str) -> bool:
    """Whether ``path`` lies in a directory still exempt from ``gate``."""
    try:
        relative = path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return False
    for directory, gates in UNDER_CONVERSION.items():
        if gate in gates and (
            relative == directory or relative.startswith(directory + "/")
        ):
            return True
    return False


__all__ = ["UNDER_CONVERSION", "exempt"]
