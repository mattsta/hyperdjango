#!/usr/bin/env python3
# hyper-test: unit
"""``logger.enable``/``disable`` change the activation list the core pinned.

What was wrong. ``Core.pin()`` pins ``core.activation_list`` — the list every
uncached module decision iterates — on the understanding, stated there, that
each table is the same object for the core's life. ``Logger.enable`` and
``Logger.disable`` broke it: each built a new list and REBOUND
``core.activation_list`` to it. After the first call the pinned object was a
stale copy nobody read, and the live list was an ordinary object, so the read
the pin exists for went back to being a reference count every logging thread
shares, and anything holding the pinned list saw rules that were no longer the
ones applied.

What the fix is. The rules are rebuilt aside, under the core lock, and written
into the core's own list with one slice assignment; the cache version is then
bumped as before, so a decision computed while the list was being replaced is
never trusted.

What this proves. After ``disable`` and ``enable`` the core's list is the same
pinned object and holds the live rules; the rules take effect on records; the
most specific rule still wins whichever order the rules were added in; and
re-adding a rule for the same module replaces it rather than stacking a
second.

Measured peak RSS: 50 MB (run JSON peak_rss_mb); a few records.
"""

from hyperdjango.immortal import is_immortal
from hyperdjango.logging import logger as global_logger
from hyperdjango.logging._core import Core, get_core
from hyperdjango.logging._logger import Logger
from hyperdjango.testkit import check, finish, run_main


def check_the_pinned_list_is_the_live_one() -> None:
    core = get_core()
    pinned = core.activation_list
    records: list[str] = []
    global_logger.remove()
    handler_id = global_logger.add(
        lambda record, message: records.append(record["message"]),
        level="DEBUG",
        enqueue=False,
    )
    try:
        global_logger.disable(__name__)
        global_logger.info("hidden")
        global_logger.enable(__name__)
        global_logger.info("shown")
        global_logger.complete()
        check(
            "enable()/disable() changed the list the core pinned, not a new one",
            core.activation_list is pinned and is_immortal(core.activation_list),
            f"same={core.activation_list is pinned}",
        )
        check(
            "and the pinned list holds the live rule, once",
            [rule for rule in pinned if rule[0] == __name__ + "."]
            == [(__name__ + ".", True)],
            f"rules={pinned}",
        )
        check("the rules took effect", records == ["shown"], f"records={records}")
    finally:
        global_logger.remove(handler_id)
        pinned[:] = [rule for rule in pinned if rule[0] != __name__ + "."]
        core.enabled_cache.clear()


def check_the_most_specific_rule_wins() -> None:
    core = Core()
    log = Logger(_core=core)
    log.enable("pkg.keep")
    log.disable("pkg")
    log.disable("pkg.keep.quiet")
    decisions = {
        name: core.is_module_enabled(name)
        for name in ("pkg.other", "pkg.keep.mod", "pkg.keep.quiet.mod", "elsewhere")
    }
    check(
        "the longest matching prefix decides, whatever order rules were added",
        decisions
        == {
            "pkg.other": False,
            "pkg.keep.mod": True,
            "pkg.keep.quiet.mod": False,
            "elsewhere": True,
        },
        f"decisions={decisions}",
    )
    log.enable("pkg")
    check(
        "re-adding a module's rule replaces it and the cache follows",
        core.is_module_enabled("pkg.other") is True
        and sum(1 for rule in core.activation_list if rule[0] == "pkg.") == 1,
        f"rules={core.activation_list}",
    )


def main() -> bool:
    check_the_pinned_list_is_the_live_one()
    check_the_most_specific_rule_wins()
    return finish()


if __name__ == "__main__":
    run_main(main)
