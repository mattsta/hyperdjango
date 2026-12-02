#!/usr/bin/env python3
# hyper-test: unit
"""The wrk harness's generated Lua scripts are valid, or the run is refused.

``scripts/_wrk_bench.py`` drives every non-GET target through a generated
Lua script. wrk reports a script that does not parse and then carries on
WITHOUT it — benchmarking a plain GET of the same URL, so a write endpoint
was measured as a 405 at wire speed. This proves:

* a target with a method, a JSON body full of quotes, backslashes and
  bracket sequences, and headers produces a script wrk loads without a
  script error (wrk is run on it, against a port nothing listens on);
* ``run_wrk`` refuses the numbers when wrk does report a script error.

Peak RSS: 40 MB measured.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import (  # noqa: E402
    LOGS,
    WrkConfig,
    WrkTarget,
    _write_wrk_script,
    run_wrk,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

CLOSED = "http://127.0.0.1:9/"
ONE_SECOND = WrkConfig(duration="1s", threads=1, connections=1, multi_run=1)


def main() -> bool:
    target = WrkTarget(
        slug="lua_selftest",
        path="/v2/enqueue",
        label="self-test",
        method="POST",
        body='{"a": "q\\"uote", "b": "]]", "c": "]=]", "d": [[1]]}',
        headers=(("content-type", "application/json"), ("x-thing", "[[x]]")),
    )
    script = _write_wrk_script(target)
    try:
        run_wrk(CLOSED, ONE_SECOND, script)
    except RuntimeError as exc:
        loaded, why = False, str(exc)
    else:
        loaded, why = True, ""
    check(
        "a script with a method, a hostile body and headers loads in wrk", loaded, why
    )

    broken = LOGS / "wrk_lua_selftest_broken.lua"
    broken.write_text("wrk.method = = 'POST'\n")
    try:
        run_wrk(CLOSED, ONE_SECOND, broken)
    except RuntimeError:
        refused = True
    else:
        refused = False
    check("a script wrk reports as broken is refused, not measured as a GET", refused)
    broken.unlink(missing_ok=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
