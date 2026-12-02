#!/usr/bin/env python3
# hyper-test: unit
"""The header map's methods name their base; none goes through super().

Run: uv run hyper-test header_map_shape

What was wrong
--------------
``CaseInsensitiveDict`` — the map every request's headers live in, read by
every middleware and by the dispatch boundary itself — reached ``dict``
through zero-argument ``super()`` in ``get``, ``__getitem__``,
``__contains__``, ``__setitem__`` and ``__init__``. A zero-argument
``super()`` loads the method's ``__class__`` closure cell on every call,
and a closure cell is one shared object every thread references: two
header gets on a per-thread request measured four per cent of the
machine's control on twenty-four threads with the class already pinned,
and the identical map with ``dict.get(self, ...)`` measured the control.
The request-id mint above it was capped at sixteen per cent by those two
gets alone.

What this proves
----------------
* SHAPE: no method of the class references ``super`` or carries a
  ``__class__`` free variable — put one ``super()`` back and this names the
  method.
* BEHAVIOUR: lookups are case-insensitive through every entry point, the
  adopt path keeps lowercase keys as given, a missing key answers the
  default, and assignment lowercases.
* WIDTH: twenty-four threads reading their own maps get their own values.

Measured peak RSS: 68 MB.
"""

import threading

from hyperdjango.request import CaseInsensitiveDict
from hyperdjango.testkit import check, finish, run_main

_METHODS = ("__init__", "__setitem__", "__getitem__", "__contains__", "get")


def check_shape() -> None:
    for name in _METHODS:
        code = getattr(
            CaseInsensitiveDict, name
        ).__code__  # dynamic-attr: the method is named by the list under test
        check(
            f"{name} does not reference super",
            "super" not in code.co_names,
            f"co_names={code.co_names}",
        )
        check(
            f"{name} carries no __class__ cell",
            "__class__" not in code.co_freevars,
            f"freevars={code.co_freevars}",
        )


def check_behaviour() -> None:
    headers = CaseInsensitiveDict({"Content-Type": "text/plain", "X-Request-ID": "abc"})
    check("get is case-insensitive", headers.get("content-type") == "text/plain")
    check("getitem is case-insensitive", headers["x-request-id"] == "abc")
    check("contains is case-insensitive", "CONTENT-TYPE" in headers)
    check(
        "a missing key answers the default",
        headers.get("traceparent", "none") == "none",
    )
    headers["Accept"] = "*/*"
    check("assignment lowercases the key", dict.get(headers, "accept") == "*/*")
    adopted = CaseInsensitiveDict._adopt_lowercased({"host": "h", "accept": "a"})
    check(
        "the adopt path keeps the pairs as given",
        adopted.get("Host") == "h" and adopted["ACCEPT"] == "a",
    )
    from_pairs = CaseInsensitiveDict([("A", 1), ("a", 2)])
    check(
        "last value wins on a case collision",
        from_pairs["a"] == 2 and len(from_pairs) == 1,
    )


def check_width() -> None:
    wrong: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        own = CaseInsensitiveDict({"X-Thread": str(index)})
        for _ in range(5000):
            if own.get("x-thread") != str(index) or own["X-THREAD"] != str(index):
                with lock:
                    wrong.append(str(index))
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("24 threads read their own maps", not wrong, ", ".join(wrong[:5]))


def main() -> bool:
    check_shape()
    check_behaviour()
    check_width()
    return finish()


if __name__ == "__main__":
    run_main(main)
