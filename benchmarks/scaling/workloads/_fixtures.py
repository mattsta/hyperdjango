"""Per-thread copies of the inputs a workload feeds its subject.

Every argument a workload passes into the code under test is itself an object
whose reference count is touched on the call. If twenty-four threads pass the
SAME module-level string, that one shared refcount is in the loop, and the
curve then measures the harness rather than the subject — which is how three
wrong conclusions were drawn before the measurement discipline was written
down. Python interns string literals and small integers, so "write the literal
again" does not give you a different object; these helpers force one.

They are for the INPUTS. The subject itself is usually meant to be shared — one
router, one engine, one settings table is what an application has, and whether
reaching it scales is the question being asked.
"""


def own_str(text: str) -> str:
    """A string equal to ``text`` that is not the interned literal.

    Joining two slices forces a build: ``str(text)`` and ``text[:]`` both hand
    back the very object they were given.
    """
    return "".join([text[:1], text[1:]])


def own_bytes(data: bytes) -> bytes:
    """Bytes equal to ``data`` that are not the shared literal."""
    return b"".join([data[:1], data[1:]])


def own_float(value: float) -> float:
    """A float equal to ``value`` that is not the code object's constant.

    A float literal is one constant object every thread running that code
    shares, and a validated model stores the value it is handed, so a shared
    literal puts one reference count in every thread's loop. Parsing its text
    builds a fresh object, as a request body's parse does.
    """
    return float(repr(value))


def drive_ready_coroutine(coro) -> object:
    """Drive a coroutine that never suspends to its return value.

    An event loop is deliberately not used: ``asyncio.run`` per call costs more
    than the path it would be timing, and these workloads are about what the
    code under test reads, not about the loop. Every await on the paths driven
    this way completes on its first step, so the first ``send`` returns the
    answer. A shape that ever did suspend raises here rather than being
    silently mismeasured.
    """
    try:
        coro.send(None)
    except StopIteration as finished:
        return finished.value
    coro.close()
    raise RuntimeError(
        "the coroutine suspended: this workload measures a synchronous path "
        "and cannot time a coroutine that yields"
    )
