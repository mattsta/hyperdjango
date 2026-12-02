#!/usr/bin/env python3
"""A channel group lives while it has members, bounded like a channel.

What was wrong. ``ChannelLayer.group(name)`` put every group it was asked for
into ``layer._groups`` and nothing took one out except an explicit
``remove_group``. Group names are routinely per user or per connection
(``notifications:<user>``, a room's audience), so a served process held one
``ChannelGroup`` with its member set for every name ever used, for its whole
life — the same unbounded growth channel lifetime was fixed for, left in the
group half of the layer.

What the fix is. A group is live — held by the layer, listed by
``group_names()``, counted against ``CHANNELS_MAX_LIVE`` — while it has a
member. The ``add`` that gives it its first member and the ``discard`` that
takes its last change it under the layer's lock and the group's lock,
re-reading it, so an add racing the release either lands first (and the group
stays) or makes it live again. Every group object still referenced is indexed
weakly by name, so ``group(name)`` hands every caller the same object while
one lives. Past the bound the add is refused with ``ChannelLimitError``
naming the setting and the group, having registered nothing.

What this proves. Add/discard churn over thousands of names leaves no live
group and no group object; a group held across its release is still the group
of its name and live again on its next add; ``remove_group`` drops a live group
and its members; one more live group than the bound is refused by name,
registers nothing, and a released group frees its place; and eight threads
adding and discarding their own members on shared groups never find a member
they just added missing or its group not live, and leave nothing live.

Measured peak RSS: below the runner's sampling (``peak_rss_mb`` 0.0, a
0.4 s file); one interpreter and at most 5000 small groups at once.

# hyper-test: unit
"""

import gc
import threading

from hyperdjango.channels import (
    CHANNELS_LIMIT_SETTING,
    ChannelLimitError,
    InMemoryChannelLayer,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

#: Distinct names the group churn runs through.
GROUP_CHURN = 5_000

#: Threads and iterations of the concurrent membership test.
MEMBER_THREADS = 8
MEMBER_ITERATIONS = 1_500


def test_group_lifetime() -> None:
    layer = InMemoryChannelLayer()
    for n in range(GROUP_CHURN):
        grp = layer.group(f"g{n}")
        grp.add(f"member{n}")
        grp.discard(f"member{n}")
    del grp
    gc.collect()
    check("group churn leaves no live group", layer.group_names() == [])
    check(
        "and no group object", len(layer._group_handles) == 0, len(layer._group_handles)
    )

    held = layer.group("held")
    held.add("a")
    held.discard("a")
    check("an emptied group is released", layer.group_names() == [])
    held.add("b")
    check(
        "a group held across its release is still the group of its name, "
        "live again on its next add",
        layer.group("held") is held and layer.group_names() == ["held"],
    )
    check(
        "remove_group drops it now",
        layer.remove_group("held") and held.members() == set(),
    )

    with override_setting(CHANNELS_LIMIT_SETTING, 3):
        bound = InMemoryChannelLayer()
        for n in range(3):
            bound.group(f"b{n}").add("m")
        extra = bound.group("b3")
        try:
            extra.add("m")
            message = ""
        except ChannelLimitError as err:
            message = str(err)
        check(
            "one more live group is refused, naming the setting and the group",
            CHANNELS_LIMIT_SETTING in message and "'b3'" in message,
            message,
        )
        check(
            "and registers nothing",
            len(bound.group_names()) == 3 and extra.members() == set(),
        )
        bound.group("b0").discard("m")
        extra.add("m")
        check("a released group frees its place", "b3" in bound.group_names())


def test_group_concurrent_membership() -> None:
    layer = InMemoryChannelLayer()
    lost: list[str] = []
    shared = [f"shared{n}" for n in range(3)]

    def worker(index: int) -> None:
        for i in range(MEMBER_ITERATIONS):
            name = shared[(index + i) % len(shared)]
            member = f"w{index}"
            grp = layer.group(name)
            grp.add(member)
            if (
                member not in layer.group(name).members()
                or name not in layer.group_names()
            ):
                lost.append(f"{name}/{member}")
            grp.discard(member)

    threads = [
        threading.Thread(target=worker, args=(i,)) for i in range(MEMBER_THREADS)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        "a member just added is in its group and the group is live, whatever "
        "other threads add and discard",
        lost == [],
        lost[:5],
    )
    check("and nothing is live after everyone left", layer.group_names() == [])


def main() -> bool:
    test_group_lifetime()
    test_group_concurrent_membership()
    return finish()


if __name__ == "__main__":
    run_main(main)
