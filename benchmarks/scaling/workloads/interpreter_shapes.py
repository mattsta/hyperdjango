"""What CPython 3.15 changed about sharing — reference rows, in twins.

Every row here measures a SHAPE the platform's rules are written about, so a
sweep on a new interpreter answers whether the rule still holds rather than
the rule being carried forward on the old numbers.

``frozendict`` (PEP 814) against ``dict``, both shared module tables holding
ordinary (unpinned) values, reached by name on every call:

* ``get`` — the settings shape. A pinned dict is ``immortal_dict_get``
  (thread_state); these say what an unpinned frozendict reads at, and what
  pinning one adds.
* a copy (``dict(table)``) and a ``**table`` unpack into a call. Rule 7: copying
  or unpacking a SHARED dict takes the container's lock, pinned or not
  (0.65x vs 5.96x owned on 3.14t). A frozendict cannot change, so a reader has
  no reason to lock it — whether 3.15 actually skips the lock is what these
  rows say.

An ordinary module-level object read by name, unpinned and pinned. On 3.14t
the unpinned read was a contended reference count (rule 1: 0.12x against
5.7x pinned). 3.15 was seen moving such an object to deferred reference
counting mid-run, on its own; if it does that generally, the unpinned row
reads at the pinned one's rate and the pin is no longer what scales it.

A bound call built once and called from every thread, two ways: a closure
with ordinary cells, and a closure pinned with its cells (``immortal.bind``).
The ordinary closure does not scale (rule 4), which is why the platform's
field validators, coercers and key splitters are pinned closures; these rows
re-measure both on every sweep.

A float formatted with ``%g`` against the same float through ``repr``, from
Python. Rule 9 says macOS ``printf``-family formatting takes a process-wide
locale lock, so NATIVE code formats floats with ``PyOS_double_to_string`` and
never ``snprintf("%g")``. Python's own ``%`` formatting of a float never
reaches C ``printf`` — it is ``PyOS_double_to_string`` too — so these rows
hold that both spellings are lock-free from Python (118 % / 136 % of control
on 3.15): the rule's scope is native code, where no entry point calls
``snprintf`` any more.

Every subject is defined here, not in the platform, so a row measures the
shape and nothing else.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.immortal import bind, immortal, pin_class

_COVERS = ("hyperdjango/immortal.py",)
_AREA = "interpreter"

#: Settings-shaped values, built at run time so none is an interned literal or
#: a cached small int (3.15 caches -5..1024): each is an ordinary object.
_PREFIX: str = own_str("hyperdjango")
_VERSION: int = 5000 + len(_PREFIX)
_SLASH: str = own_str("append")


def _values() -> dict[str, str | int]:
    return {
        "APPEND_SLASH": _SLASH,
        "CACHE_KEY_PREFIX": _PREFIX,
        "CACHE_VERSION": _VERSION,
    }


#: The twins, neither pinned.
_DICT: dict[str, str | int] = _values()
_FROZEN: frozendict[str, str | int] = frozendict(_values())

#: A frozendict pinned with what it holds — the platform's process-lifetime shape.
_PINNED_FROZEN: frozendict[str, str | int] = immortal(
    frozendict(
        {
            "APPEND_SLASH": immortal(own_str("append")),
            "CACHE_KEY_PREFIX": immortal(own_str("hyperdjango")),
            "CACHE_VERSION": immortal(6000 + len(_PREFIX)),
        }
    )
)


class _Holder:
    """A module-level object a request reads one attribute of."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value


_HELD: _Holder = _Holder(own_str("held"))
_HELD_PINNED: _Holder = immortal(_Holder(immortal(own_str("held"))))


def _add(left: int, right: int) -> int:
    """What every bound-call row binds one argument of."""
    return left + right


immortal(_add)


def _ordinary_closure(left: int) -> Callable[[int], int]:
    def call(right: int) -> int:
        return _add(left, right)

    return call


_BOUND_CLOSURE: Callable[[int], int] = immortal(_ordinary_closure(1))
_BOUND_PINNED_CLOSURE: Callable[[object], int] = bind(_add, 1)


class _Service:
    """A long-lived object whose method every thread calls."""

    def handle(self, value: int) -> int:
        return value + 1


pin_class(_Service)
_SERVICE: _Service = _Service()
_SERVICE_PINNED: _Service = immortal(_Service())
# A bound method stored once — a route handler, a registered callback.
_STORED_METHOD: Callable[[int], int] = _SERVICE.handle
_STORED_METHOD_PINNED: Callable[[int], int] = immortal(_SERVICE_PINNED.handle)


def _take(**settings: str | int) -> int:
    """What a ``**table`` unpack is handed to."""
    return len(settings)


def make_shared_dict_get(_index: int) -> Callable[[int], None]:
    key = own_str("CACHE_KEY_PREFIX")

    def work(_i: int) -> None:
        _DICT.get(key)

    return work


def make_shared_frozendict_get(_index: int) -> Callable[[int], None]:
    key = own_str("CACHE_KEY_PREFIX")

    def work(_i: int) -> None:
        _FROZEN.get(key)

    return work


def make_shared_frozendict_get_pinned(_index: int) -> Callable[[int], None]:
    key = own_str("CACHE_KEY_PREFIX")

    def work(_i: int) -> None:
        _PINNED_FROZEN.get(key)

    return work


def make_shared_dict_copy(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        dict(_DICT)

    return work


def make_shared_frozendict_copy(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        dict(_FROZEN)

    return work


def make_shared_dict_unpack(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _take(**_DICT)

    return work


def make_shared_frozendict_unpack(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _take(**_FROZEN)

    return work


def make_module_object_read(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _HELD.value  # noqa: B018 — the read is the subject

    return work


def make_module_object_read_pinned(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _HELD_PINNED.value  # noqa: B018 — the read is the subject

    return work


def make_bound_closure_call(_index: int) -> Callable[[int], None]:
    call = _BOUND_CLOSURE

    def work(i: int) -> None:
        call(i)

    return work


def make_bound_pinned_closure_call(_index: int) -> Callable[[int], None]:
    call = _BOUND_PINNED_CLOSURE

    def work(i: int) -> None:
        call(i)

    return work


def make_stored_bound_method_call(_index: int) -> Callable[[int], None]:
    call = _STORED_METHOD

    def work(i: int) -> None:
        call(i)

    return work


def make_stored_bound_method_pinned_call(_index: int) -> Callable[[int], None]:
    call = _STORED_METHOD_PINNED

    def work(i: int) -> None:
        call(i)

    return work


def make_method_call_on_pinned(_index: int) -> Callable[[int], None]:
    service = _SERVICE_PINNED

    def work(i: int) -> None:
        service.handle(i)

    return work


def make_float_format_g(index: int) -> Callable[[int], None]:
    value = 1.0 / (3 + index)

    def work(_i: int) -> None:
        "%g" % value  # noqa: B018, UP031 — the formatting path is the subject

    return work


def make_float_repr(index: int) -> Callable[[int], None]:
    value = 1.0 / (3 + index)

    def work(_i: int) -> None:
        repr(value)

    return work


def _row(
    name: str,
    make_work: Callable[[int], Callable[[int], None]],
    description: str,
    reference: str,
) -> Callable[[], ScalingWorkload]:
    def build() -> ScalingWorkload:
        return ScalingWorkload(
            name=name,
            area=_AREA,
            make_work=make_work,
            description=description,
            reference=reference,
            covers=_COVERS,
        )

    return build


_DICT_TWIN = "the dict twin the frozendict rows are read against"
_FROZEN_SHAPE = "frozendict (PEP 814) as the shape of shared tables: decides plan C3"
_DEFERRAL = "3.15 automatic deferred refcounting: decides which rule-1 pins stay"
_BOUND = "rule 4: the shape of a bound call built once"
_STORED_METHOD_ROW = (
    "a bound method stored and called from every thread: stored vs pinned vs a call"
)
_LOCALE = "rule 9 scope: float formatting from Python never takes the C locale lock"

for _build in (
    _row(
        "shared_dict_get",
        make_shared_dict_get,
        "get on a shared, unpinned module dict with ordinary values",
        _DICT_TWIN,
    ),
    _row(
        "shared_frozendict_get",
        make_shared_frozendict_get,
        "get on a shared, unpinned module frozendict with ordinary values",
        _FROZEN_SHAPE,
    ),
    _row(
        "shared_frozendict_get_pinned",
        make_shared_frozendict_get_pinned,
        "get on a pinned module frozendict holding pinned values",
        _FROZEN_SHAPE,
    ),
    _row(
        "shared_dict_copy",
        make_shared_dict_copy,
        "dict(table) of a shared module dict (rule 7: a copy takes its lock)",
        _DICT_TWIN,
    ),
    _row(
        "shared_frozendict_copy",
        make_shared_frozendict_copy,
        "dict(table) of a shared module frozendict",
        _FROZEN_SHAPE,
    ),
    _row(
        "shared_dict_unpack",
        make_shared_dict_unpack,
        "f(**table) from a shared module dict (rule 7: an unpack takes its lock)",
        _DICT_TWIN,
    ),
    _row(
        "shared_frozendict_unpack",
        make_shared_frozendict_unpack,
        "f(**table) from a shared module frozendict",
        _FROZEN_SHAPE,
    ),
    _row(
        "module_object_read",
        make_module_object_read,
        "an attribute of an ordinary module-level object, read by name",
        _DEFERRAL,
    ),
    _row(
        "module_object_read_pinned",
        make_module_object_read_pinned,
        "the same read on a pinned object (rule 1)",
        _DEFERRAL,
    ),
    _row(
        "bound_closure_call",
        make_bound_closure_call,
        "a pinned closure with ordinary cells, shared, called",
        _BOUND,
    ),
    _row(
        "bound_pinned_closure_call",
        make_bound_pinned_closure_call,
        "a closure pinned with its cells (immortal.bind), shared, called",
        _BOUND,
    ),
    _row(
        "stored_bound_method_call",
        make_stored_bound_method_call,
        "a bound method of an ordinary object, stored once, called by every thread",
        _STORED_METHOD_ROW,
    ),
    _row(
        "stored_bound_method_pinned_call",
        make_stored_bound_method_pinned_call,
        "the same bound method pinned, over a pinned instance",
        _STORED_METHOD_ROW,
    ),
    _row(
        "method_call_on_pinned",
        make_method_call_on_pinned,
        "the method called through the pinned instance each time",
        _STORED_METHOD_ROW,
    ),
    _row(
        "float_format_g",
        make_float_format_g,
        "an owned float formatted with %g",
        _LOCALE,
    ),
    _row(
        "float_repr",
        make_float_repr,
        "the same float through repr (PyOS_double_to_string)",
        _LOCALE,
    ),
):
    register(_build)
