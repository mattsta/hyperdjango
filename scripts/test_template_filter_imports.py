"""The `tojson` and `groupby` filters stopped reaching into Python per application.

# hyper-test: unit

What was wrong
--------------
`applyNativeFilter` served `{{ x|tojson }}` by calling
`PyImport_ImportModule("json")` and then `PyObject_GetAttrString(mod, "dumps")`
— PER FILTER APPLICATION, so once for every value a template serialised, on
every render, from every worker thread at once. `{{ xs|groupby('k') }}` did the
same with `collections` and `OrderedDict`. An import is a `sys.modules` lookup
plus an incref and a decref of the module object; the attribute read is another
pair on the callable. On free-threaded 3.14 a reference count on a shared
object is the contended thing — a thread that decrefs an object another thread
owns queues that decref onto the owner's biased-refcount queue and takes the
owner's mutex to do it — so the filter's cost grew with the number of threads
rendering rather than shrinking. Measured before the fix, `tojson` over twenty
small dicts reached 11% of the machine's own no-shared-state control at
twenty-four threads; `groupby` reached 36%.

What the fix is
---------------
`tojson` renders through the extension's own JSON writer (`json_writer.zig`,
`serializeForTemplate`), so no Python callable is involved at all for the plain
filter. The writer spells the document the way `json.dumps` spells it with its
own defaults — `", "` and `": "` separators, `ensure_ascii=True`, the bare
non-finite tokens — because a template's output IS the product and those bytes
are what every existing template already emits. `json.dumps` itself is resolved
once and pinned, and is still what answers a `tojson(...)` call carrying
keyword arguments and what NAMES the refusal for a value the writer will not
serialise. `groupby` builds its groups in a plain dict — which has preserved insertion
order since 3.7, the only property it ever wanted from `OrderedDict` — and
walks them back with `PyDict_Next`, so it reaches no Python object at all.

What this proves
----------------
That the two filters produce the same bytes they produced before, for every
shape in the corpus below and in both autoescape settings; that the HTML
escaping `tojson` applies on top is unchanged; that twenty-four threads
rendering at once agree with one thread; that neither filter reads its Python
dependency however many times it is applied; and that what IS resolved once is
pinned.

Reverting either filter — restoring the per-application import — fails the
"reads its dependency zero times" checks and the source checks.

Measured peak RSS: 59.2 MB (run JSON `peak_rss_mb`).

"""

import decimal
import enum
import json
import re
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from hyperdjango.native import _is_immortal
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_ENGINE_ZIG = REPO_ROOT / "zig/src/template_engine.zig"
JSON_WRITER_ZIG = REPO_ROOT / "zig/src/json_writer.zig"
SERVER_ZIG = REPO_ROOT / "zig/src/server.zig"


def same(name: str, expected: object, got: object) -> bool:
    """One equality assertion, with both sides in the failure detail."""
    return check(name, got == expected, f"expected {expected!r}, got {got!r}")


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 9


@dataclass(frozen=True, slots=True)
class Shape:
    """One value the `tojson` filter must spell exactly as `json.dumps` does."""

    label: str
    value: object


# Every shape `json.dumps` can spell on its own. The filter's output for each
# of these is compared against `json.dumps(value)` literally, because that call
# is what the filter used to make.
DUMPABLE: tuple[Shape, ...] = (
    Shape("empty dict", {}),
    Shape("empty list", []),
    Shape("flat dict", {"a": 1, "b": 2}),
    Shape("nested", {"a": {"b": [1, {"c": 2}]}}),
    Shape("unicode", {"name": "Ünïcødé — 中文 🎉"}),
    Shape("unicode key", {"clé": "valeur"}),
    Shape("control chars", {"s": "tab\there\nnew\rret\x00nul\x08bs\x0cff\x7fdel"}),
    Shape("quotes and slashes", {"s": 'he said "hi" \\ back'}),
    Shape("html payload", {"s": "</script><b>&'"}),
    Shape("none", None),
    Shape("true", True),
    Shape("false", False),
    Shape("int", 42),
    Shape("big int", 2**70),
    Shape("negative int", -17),
    Shape("float", 1.25),
    Shape("float precision", 0.1 + 0.2),
    Shape("float exponent", 1e300),
    Shape("nan", float("nan")),
    Shape("inf", float("inf")),
    Shape("negative inf", float("-inf")),
    Shape("nan inside", {"x": float("nan")}),
    Shape("inf inside list", [float("inf"), float("-inf")]),
    Shape("string", "plain"),
    Shape("list of mixed", [1, "two", None, True, 3.5]),
    Shape("int enum", Level.HIGH),
    Shape("deep-ish", {"a": {"b": {"c": {"d": {"e": [1, 2, 3]}}}}}),
    Shape("empty string", ""),
    Shape("astral only", "🜨𝕏"),
    Shape("tuple", (1, 2, 3)),
)

# Shapes `json.dumps` REFUSES and this platform's writer has one obvious JSON
# form for. They used to abort the render with a TypeError; they now render.
PLATFORM_FORMS: tuple[tuple[str, object, str], ...] = (
    ("str enum", Colour.RED, '"red"'),
    ("str enum nested", {"c": Colour.BLUE}, '{"c": "blue"}'),
    ("set", {7}, "[7]"),
)


class _CountingModule(ModuleType):
    """A stand-in for a real module that counts reads of ONE attribute.

    `PyImport_ImportModule` answers out of `sys.modules`, so an import inside
    the extension never reaches an import hook and cannot be counted there.
    What it does do is read an attribute off whatever object `sys.modules`
    holds — so the module in `sys.modules` is the place to count from. Every
    other attribute is served out of the real module's namespace, so code that
    happens to use the module during the window behaves exactly as before.
    """

    def __init__(self, real: ModuleType, watched: str) -> None:
        # The bookkeeping goes in FIRST: `__getattribute__` below reads it on
        # every attribute access, and the next two lines are attribute
        # accesses. It is read back through `object.__getattribute__` rather
        # than by name, so it cannot count itself.
        object.__setattr__(self, "_watched", watched)
        object.__setattr__(self, "_reads", 0)
        super().__init__(real.__name__, real.__doc__)
        object.__getattribute__(self, "__dict__").update(real.__dict__)

    # dynamic-attr: this class exists to observe attribute reads by name; a
    # module's namespace is not a fixed set of properties and cannot be spelled
    # as one.
    def __getattribute__(self, name: str) -> object:
        if name == object.__getattribute__(self, "_watched"):
            object.__setattr__(
                self, "_reads", object.__getattribute__(self, "_reads") + 1
            )
        return object.__getattribute__(self, name)


def count_module_reads(
    module_name: str, attr: str, work: Callable[[], str]
) -> tuple[int, str]:
    """Run `work()`, counting reads of `<module_name>.<attr>` while it runs."""
    real = sys.modules[module_name]
    probe = _CountingModule(real, attr)
    sys.modules[module_name] = probe
    try:
        result = work()
    finally:
        sys.modules[module_name] = real
    return object.__getattribute__(probe, "_reads"), result


def filter_block(name: str) -> str:
    """The source of one `applyNativeFilter` branch, brace-balanced."""
    source = TEMPLATE_ENGINE_ZIG.read_text(encoding="utf-8")
    start = source.index(f"        {name} => {{")
    depth = 0
    for i in range(start, len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
    raise AssertionError(f"{name} branch never closed")


def check_tojson_parity() -> None:
    """Every value `json.dumps` can spell, spelled the same way.

    The whole corpus renders inside one counting window. Matching bytes alone
    would not prove anything about WHICH serializer produced them — the
    fallback produces the same bytes by construction — so the reads counter is
    what says the native writer answered every shape here.
    """
    plain = TemplateEngine(autoescape=False, auto_reload=False)
    # One warm render first: the first `tojson` of the process is allowed to
    # resolve things, and this check is about the steady state.
    plain.render_string("{{ v|tojson }}", {"v": {"warm": 1}})

    def render_corpus() -> str:
        return "\x00".join(
            plain.render_string("{{ v|tojson }}", {"v": shape.value})
            for shape in DUMPABLE
        )

    reads, joined = count_module_reads("json", "dumps", render_corpus)
    same("the whole tojson corpus renders without reading json.dumps", 0, reads)
    for shape, got in zip(DUMPABLE, joined.split("\x00"), strict=True):
        same(f"tojson {shape.label} matches json.dumps", json.dumps(shape.value), got)

    for label, value, expected in PLATFORM_FORMS:
        try:
            got = plain.render_string("{{ v|tojson }}", {"v": value})
        except Exception as exc:  # noqa: BLE001 - a refusal is the failure
            got = f"<refused: {exc}>"
        same(f"tojson {label} takes the platform's JSON form", expected, got)


def check_tojson_kwargs() -> None:
    """A `tojson(...)` call keeps every keyword argument it ever honoured."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)
    data = {"b": 2, "a": 1, "é": "ü"}
    cases = (
        ("indent=2", json.dumps(data, indent=2)),
        ("sort_keys=True", json.dumps(data, sort_keys=True)),
        ("ensure_ascii=False", json.dumps(data, ensure_ascii=False)),
        ("separators=(',', ':')", json.dumps(data, separators=(",", ":"))),
    )
    for arg, expected in cases:
        got = plain.render_string("{{ v|tojson(" + arg + ") }}", {"v": data})
        same(f"tojson({arg}) is unchanged", expected, got)


def check_tojson_escaping() -> None:
    """The HTML escaping applied on top of the JSON is byte-for-byte the same."""
    html = TemplateEngine(autoescape=True, auto_reload=False)
    payload = {"s": '</script><b>&\'"x"'}
    expected = (
        json.dumps(payload)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("'", "\\u0027")
    )
    got = html.render_string("{{ v|tojson }}", {"v": payload})
    same("tojson under autoescape escapes < > & '", expected, got)
    check("no raw </script> survives", "</script>" not in got, got)
    same("the escaped form is still JSON", payload, json.loads(got))

    unicode_payload = {"t": "café & <tag>"}
    got_unicode = html.render_string("{{ v|tojson }}", {"v": unicode_payload})
    same(
        "tojson under autoescape still ascii-escapes unicode",
        json.dumps(unicode_payload)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026"),
        got_unicode,
    )

    # An argumented call goes through `json.dumps` and must be escaped the same.
    got_kwargs = html.render_string("{{ v|tojson(sort_keys=True) }}", {"v": payload})
    same("tojson(sort_keys=True) under autoescape is escaped too", expected, got_kwargs)


def check_tojson_refusals() -> None:
    """A value with no JSON form still stops the render, by the same name."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)

    class Opaque:
        __slots__ = ()

    named = ""
    try:
        plain.render_string("{{ v|tojson }}", {"v": Opaque()})
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        named = str(exc)
    check(
        "an unserialisable value refuses with json's own message",
        "not JSON serializable" in named,
        named,
    )

    undefined_refused = False
    try:
        plain.render_string("{{ nope|tojson }}", {})
    except Exception:  # noqa: BLE001 - only that it refused
        undefined_refused = True
    check("an undefined value still refuses", undefined_refused)

    # A non-str key would reach the script as its text — {1: "a"} parses as
    # {"1": "a"} — so tojson refuses it by name instead of json.dumps's coercion.
    key_refusal = ""
    try:
        plain.render_string("{{ v|tojson }}", {"v": {1: "a", None: "c", 2.5: "d"}})
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        key_refusal = str(exc)
    check(
        "a non-str key refuses the render by name",
        "must be str" in key_refusal,
        key_refusal,
    )


def check_groupby_parity() -> None:
    """`groupby` groups in first-seen key order, with the same shape."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)
    rows = [
        {"k": "b", "n": 1},
        {"k": "a", "n": 2},
        {"k": "b", "n": 3},
        {"k": "a", "n": 4},
        {"k": "c", "n": 5},
    ]
    got = plain.render_string(
        "{% for g in rows|groupby('k') %}{{ g.grouper }}={{ g.list|length }};{% endfor %}",
        {"rows": rows},
    )
    same("groupby keeps first-seen key order", "b=2;a=2;c=1;", got)

    members = plain.render_string(
        "{% for g in rows|groupby('k') %}"
        "{% for r in g.list %}{{ r.n }},{% endfor %}|"
        "{% endfor %}",
        {"rows": rows},
    )
    same("groupby keeps member order inside a group", "1,3,|2,4,|5,|", members)

    empty = plain.render_string(
        "[{% for g in rows|groupby('k') %}x{% endfor %}]",
        {"rows": []},
    )
    same("groupby over an empty list makes no groups", "[]", empty)

    missing = plain.render_string(
        "{% for g in rows|groupby('nope') %}{{ g.grouper }}={{ g.list|length }};{% endfor %}",
        {"rows": rows},
    )
    same("groupby on an absent key makes one None group", "None=5;", missing)


def check_reads_once() -> None:
    """Neither filter reads its Python dependency per application."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)
    rows = [{"k": "abcd"[i % 4], "n": i} for i in range(20)]
    ctx: dict[str, object] = {"rows": rows}

    # Warm both filters first, so what is counted below is the STEADY state —
    # the cadence a server runs at, not the process's first render.
    plain.render_string("{{ rows|tojson }}", ctx)
    plain.render_string(
        "{% for g in rows|groupby('k') %}{{ g.grouper }}{% endfor %}", ctx
    )

    def render_tojson() -> str:
        return plain.render_string("{% for r in rows %}{{ r|tojson }}{% endfor %}", ctx)

    dumps_reads, tojson_out = count_module_reads("json", "dumps", render_tojson)
    same("twenty tojson applications read json.dumps zero times", 0, dumps_reads)
    same(
        "and produced the json they always produced",
        "".join(json.dumps(r) for r in rows),
        tojson_out,
    )

    def render_groupby() -> str:
        return "".join(
            plain.render_string(
                "{% for g in rows|groupby('k') %}{{ g.grouper }}{% endfor %}", ctx
            )
            for _ in range(10)
        )

    od_reads, groupby_out = count_module_reads(
        "collections", "OrderedDict", render_groupby
    )
    same("ten groupby applications read OrderedDict zero times", 0, od_reads)
    same("and grouped the way they always grouped", "abcd" * 10, groupby_out)


def check_pinned() -> None:
    """What is resolved once is pinned, so reading it costs no reference count."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)

    # Force each resolve, then ask the object itself.
    plain.render_string("{{ v|tojson(sort_keys=True) }}", {"v": {"a": 1}})
    check("json.dumps is pinned", _is_immortal(json.dumps))

    plain.render_string("{{ v|tojson }}", {"v": decimal.Decimal("1.5")})
    check("decimal.Decimal is pinned", _is_immortal(decimal.Decimal))

    plain.render_string("{{ v|tojson }}", {"v": uuid.uuid4()})
    check("uuid.UUID is pinned", _is_immortal(uuid.UUID))


def check_concurrent() -> None:
    """Twenty-four threads rendering at once agree with one thread."""
    plain = TemplateEngine(autoescape=False, auto_reload=False)
    html = TemplateEngine(autoescape=True, auto_reload=False)
    source = (
        "{% for r in rows %}{{ r|tojson }}{% endfor %}"
        "{% for g in rows|groupby('k') %}{{ g.grouper }}{{ g.list|length }}{% endfor %}"
    )

    def context() -> dict[str, object]:
        return {
            "rows": [
                {"k": "abcd"[i % 4], "n": i, "s": f"ünï<{i}>&'", "f": i * 1.5}
                for i in range(20)
            ]
        }

    expected_plain = plain.render_string(source, context())
    expected_html = html.render_string(source, context())

    failures: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        engine = plain if index % 2 == 0 else html
        expected = expected_plain if index % 2 == 0 else expected_html
        ctx = context()
        for _ in range(60):
            got = engine.render_string(source, ctx)
            if got != expected:
                with lock:
                    failures.append(f"thread {index}: {got[:80]!r}")
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        "24 threads x 60 renders all agree with one thread",
        not failures,
        str(failures[:2]),
    )


def check_source() -> None:
    """Neither filter body imports anything, and what is cached is pinned."""
    tojson = filter_block("FILTER_TOJSON")
    check("the tojson branch imports no module", "PyImport_ImportModule" not in tojson)
    check(
        "the tojson branch renders through the native writer",
        "json_writer.serializeForTemplate" in tojson,
    )
    groupby = filter_block("FILTER_GROUPBY")
    check(
        "the groupby branch imports no module", "PyImport_ImportModule" not in groupby
    )
    check(
        "the groupby branch builds its groups with a C call",
        "c.PyDict_New()" in groupby,
    )
    check(
        "and reads them back without a method lookup",
        "c.PyDict_Next(groups" in groupby and "PyObject_CallMethod" not in groupby,
    )

    writer = JSON_WRITER_ZIG.read_text(encoding="utf-8")
    # Every import in the writer sits inside a resolver that pins and publishes.
    imports = re.findall(r"PyImport_ImportModule\(", writer)
    same("the writer imports exactly two things", 2, len(imports))
    same("and pins each of them", 2, writer.count("lifetime.pin("))

    server = SERVER_ZIG.read_text(encoding="utf-8")
    same(
        "the server pins the two objects it resolves once",
        2,
        server.count("lifetime.pin("),
    )


def main() -> bool:
    check_tojson_parity()
    check_tojson_kwargs()
    check_tojson_escaping()
    check_tojson_refusals()
    check_groupby_parity()
    check_reads_once()
    check_pinned()
    check_concurrent()
    check_source()
    return finish()


if __name__ == "__main__":
    run_main(main)
