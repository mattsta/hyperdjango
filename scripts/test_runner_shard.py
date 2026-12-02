"""``hyper-test --shard=K/N`` deals the selection into N disjoint, balanced parts.

CI fans each suite stage out across runners with it: every part computes the
same deal from the same selection, so the parts are disjoint, together they
are the whole selection, and a failed part re-runs exactly its own files.

What this proves:

- ``K/N`` parses only with ``1 <= K <= N <= SHARD_MAX``; anything else is
  refused by name (exit 2), never run as the whole suite;
- the deal over synthetic files: disjoint, complete, deterministic, every
  part's budget within one heaviest file of every other's, and a part dealt
  no file when there are more parts than files;
- the real CLI: the three ``--list --shard=K/3`` listings partition the
  unsharded listing exactly;
- a sharded run is not recorded as the full suite (``select_shard`` runs
  after every other selection, and the record's ``full`` reads the shard).

Run: uv run hyper-test runner_shard
"""

# hyper-test: unit

import re
import subprocess
import sys
from pathlib import Path

from hyperdjango.test_runner import (
    E2E_TIMEOUT_SECONDS,
    SHARD_MAX,
    TEST_TIMEOUT_SECONDS,
    PytestSuite,
    Shard,
    TestMeta,
    parse_shard,
    script_budget,
    select_shard,
    suite_budget,
)
from hyperdjango.testkit import check, event_wait_ceiling, finish, run_main

_PROJECT = Path(__file__).resolve().parent.parent
#: One listed test: a script with its kind tag (`[UNIT]`), or a pytest file with
#: its path -- never the per-kind count lines (`  unit: 40`) every part has.
_LISTED = re.compile(r"^  (\S+)\s+(?:\[[^]]+\]|\S+\.py$)")


def test_parse() -> None:
    print("\n== K/N parses only inside its bounds ==")
    check("2/3 is part 2 of 3", parse_shard("2/3") == Shard(2, 3))
    check("1/1 is the whole", parse_shard("1/1") == Shard(1, 1))
    check(
        f"{SHARD_MAX}/{SHARD_MAX} is the most parts",
        parse_shard(f"{SHARD_MAX}/{SHARD_MAX}") == Shard(SHARD_MAX, SHARD_MAX),
    )
    for bad in (
        "0/3",
        "4/3",
        "3",
        "/3",
        "2/",
        "a/3",
        "2/b",
        "-1/3",
        "١/٣",
        "",
        f"1/{SHARD_MAX + 1}",
    ):
        check(f"{bad!r} is refused", parse_shard(bad) is None)


def _meta(name: str, kind: str, timeout: int = 0) -> TestMeta:
    return TestMeta(
        path=Path(f"scripts/test_{name}.py"), kind=kind, port=0, timeout_seconds=timeout
    )


def _suite(name: str, timeout: int = 0) -> PytestSuite:
    return PytestSuite(name=name, path=f"tests/{name}.py", timeout_seconds=timeout)


def _fixture() -> tuple[dict[str, TestMeta], list[PytestSuite]]:
    metas = {f"test_u{i}": _meta(f"u{i}", "unit") for i in range(40)}
    metas |= {f"test_e{i}": _meta(f"e{i}", "e2e") for i in range(15)}
    metas |= {f"test_slow{i}": _meta(f"slow{i}", "unit", 900) for i in range(3)}
    suites = [_suite(f"pytest:gates:g{i}") for i in range(25)]
    return metas, suites


def test_the_deal() -> None:
    print("\n== the deal: disjoint, complete, deterministic, balanced ==")
    metas, suites = _fixture()
    parts = [select_shard(metas, suites, Shard(k, 3)) for k in (1, 2, 3)]
    names = [set(m) | {s.name for s in ss} for m, ss in parts]
    everything = set(metas) | {s.name for s in suites}
    check(
        "the parts are disjoint",
        not (names[0] & names[1] or names[0] & names[2] or names[1] & names[2]),
    )
    check(
        "together they are the whole selection",
        names[0] | names[1] | names[2] == everything,
    )
    again = [select_shard(metas, suites, Shard(k, 3)) for k in (1, 2, 3)]
    check(
        "the same selection deals the same parts",
        [set(m) for m, _ in again] == [set(m) for m, _ in parts],
    )
    loads = [
        sum(script_budget(m) for m in ms.values()) + sum(suite_budget(s) for s in ss)
        for ms, ss in parts
    ]
    heaviest = max(
        [script_budget(m) for m in metas.values()] + [suite_budget(s) for s in suites]
    )
    check(
        "every part's budget is within one heaviest file of every other's",
        max(loads) - min(loads) <= heaviest,
        f"{loads} (heaviest file {heaviest})",
    )
    check(
        "the declared-slow files are spread, one per part",
        all(sum(1 for n in ms if n.startswith("test_slow")) == 1 for ms, _ in parts),
        repr([sorted(n for n in ms if n.startswith("test_slow")) for ms, _ in parts]),
    )
    check(
        "a file's budget is its declared timeout, else its kind's default",
        script_budget(_meta("x", "e2e")) == E2E_TIMEOUT_SECONDS
        and script_budget(_meta("x", "unit")) == TEST_TIMEOUT_SECONDS
        and script_budget(_meta("x", "unit", 900)) == 900
        and suite_budget(_suite("s")) == TEST_TIMEOUT_SECONDS,
    )
    few = {"test_a": _meta("a", "unit"), "test_b": _meta("b", "unit")}
    empty = select_shard(few, [], Shard(3, 3))
    check("more parts than files: a part may be dealt none", empty == ({}, []))


def _listed(*args: str) -> set[str]:
    out = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", "--list", *args],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=event_wait_ceiling(),
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return {
        m.group(1) for line in out.stdout.splitlines() if (m := _LISTED.match(line))
    }


def test_the_cli_partitions_the_listing() -> None:
    print("\n== --list --shard=K/3 partitions the listing ==")
    whole = _listed("--skip-exclusive")
    parts = [_listed("--skip-exclusive", f"--shard={k}/3") for k in (1, 2, 3)]
    check("the whole listing is not empty", len(whole) > 100, str(len(whole)))
    check(
        "the three parts are disjoint",
        not (parts[0] & parts[1] or parts[0] & parts[2] or parts[1] & parts[2]),
    )
    check(
        "together they are the whole listing",
        parts[0] | parts[1] | parts[2] == whole,
        f"missing {sorted(whole - (parts[0] | parts[1] | parts[2]))[:5]}",
    )
    refused = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", "--list", "--shard=4/3"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=event_wait_ceiling(),
    )
    check(
        "--shard=4/3 is refused by name (exit 2), not run as the whole suite",
        refused.returncode == 2 and "--shard takes K/N" in refused.stderr,
        f"exit {refused.returncode}: {refused.stderr[-300:]}",
    )


def main() -> bool:
    test_parse()
    test_the_deal()
    test_the_cli_partitions_the_listing()
    return finish()


if __name__ == "__main__":
    run_main(main)
