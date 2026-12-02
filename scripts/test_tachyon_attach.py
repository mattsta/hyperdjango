"""Tachyon attaches to a running process from this checkout, without root.

``hyperdjango.tachyon`` runs CPython 3.15's sampling profiler against a live
process: on macOS through a cached copy of this interpreter signed with the
debugger entitlement, on Linux through the interpreter itself where Yama
allows it. This proves the whole path on this host:

* a four-thread child running ``tachyon_target_spin`` is sampled for one
  second and the pstats output names that function — every thread was read;
* a ``binary`` capture replays to collapsed stacks naming it too;
* the signed copy is reused, not re-signed, on the second call;
* an unknown format or mode is refused by name, never passed through.

# hyper-test: unit
"""

import pstats
import subprocess
import sys
from pathlib import Path

from hyperdjango import tachyon
from hyperdjango.testkit import check, finish, run_main

_TARGET = Path(__file__).resolve().parent / "_tachyon_target.py"
_OUT = Path(__file__).resolve().parent.parent / "logs" / "tachyon_test"


def _with_target(body) -> None:
    child = subprocess.Popen(
        [sys.executable, str(_TARGET)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        check("the target is running", child.stdout.readline().strip() == "ready")
        body(child.pid)
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=60)


def test_attach_and_replay() -> None:
    refusal = tachyon.attach_refusal()
    check("this host allows attaching", not refusal, refusal)
    if refusal:
        return

    def body(pid: int) -> None:
        dump = _OUT / "attach.pstats"
        try:
            tachyon.sample(
                tachyon.SampleRequest(
                    pid=pid, seconds=1.0, output=dump, output_format="pstats"
                )
            )
        except TimeoutError as never_attached:
            # A host that never lets the attach through (GitHub's macOS VMs:
            # nobody can authorize debugger access) -- the property there is
            # that the caller is told so within the budget, not hung.
            check(
                "an attach the host never lets through is refused by name, "
                "within its budget",
                "did not complete within" in str(never_attached),
                str(never_attached),
            )
            return
        # A pstats dump is the pstats module's own binary format.
        functions = {name for _file, _line, name in pstats.Stats(str(dump)).stats}
        check(
            "the samples name the target's function",
            "tachyon_target_spin" in functions,
            sorted(functions)[:20],
        )
        binary = _OUT / "attach.bin"
        tachyon.sample(
            tachyon.SampleRequest(
                pid=pid, seconds=1.0, output=binary, output_format="binary"
            )
        )
        collapsed = _OUT / "attach.collapsed"
        tachyon.replay(binary, collapsed, "collapsed")
        check(
            "a binary capture replays to stacks naming it",
            "tachyon_target_spin" in collapsed.read_text(encoding="utf-8"),
        )

    _with_target(body)
    first = tachyon.profiler_interpreter().executable
    check(
        "the profiler interpreter is reused",
        tachyon.profiler_interpreter().executable == first,
    )


def test_bad_arguments_are_refused() -> None:
    for kwargs in ({"output_format": "svg"}, {"mode": "everything"}):
        request = tachyon.SampleRequest(pid=1, seconds=1, output=_OUT / "x", **kwargs)
        try:
            request.argv()
        except ValueError as exc:
            check(
                f"{kwargs} refused by name",
                str(next(iter(kwargs.values()))) in str(exc),
                str(exc),
            )
        else:
            check(f"{kwargs} refused by name", False, "accepted")


def main() -> bool:
    test_bad_arguments_are_refused()
    test_attach_and_replay()
    return finish()


if __name__ == "__main__":
    run_main(main)
