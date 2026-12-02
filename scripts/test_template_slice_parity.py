"""A slice is its own expression node: anything slices, every bound is an expression.

# hyper-test: unit

Run: uv run hyper-test template_slice_parity

What was wrong
--------------
A slice was carried as TEXT appended to the last part of a variable path
(``items[1:3]`` became the path part ``items[1:3]``) and the render side cut
that text apart at ``:`` and ``]`` and re-parsed each bound on every render.
Anything that is not a variable path had nowhere to carry one, so a slice of a
literal, a call, a grouped expression, a filter result or a list literal was
first parsed and silently DROPPED (``'abc'[1:]`` rendered ``abc``) and later
refused with a TemplateSyntaxError — yet every one is valid Jinja2:
``(job["created"] or "")[:19]``, ``'abc'[1:]``, ``f()[1:]``,
``[1, 2, 3][::2]``, ``(x|list)[1:]``. The text form also could not hold a
bound containing ``[``, ``]`` or a string with ``:``, so ``items[:xs[0]]``
was refused too.

What this proves
----------------
* Every previously refused shape renders byte-identical to Jinja2: literals,
  calls, grouped expressions, filter results, list literals, negative and step
  bounds, expression bounds, a subscript inside a bound, ``None`` bounds, a
  slice of a slice, and the dropped-slice regression (``'abc'[1:]`` is ``bc``).
* A variable-path slice still renders what it rendered, through ``for``,
  ``set``, a filter argument, a macro argument and a macro default.
* What the subscript raises is the render's error, as in Jinja2: slicing a
  mapping is its KeyError, a string bound the interpreter's TypeError, an
  undefined target an UndefinedError, an undefined bound the TypeError.
* A template full of slices survives the bytecode cache and renders the same.
* A fourth slice part (``[1:2:3:4]``) is still refused at compile, at its colon.

What follows a subscript, a slice or an attribute
-------------------------------------------------
One lookup rule for ``a.b``, ``a[k]`` and ``a[i:j]``, in each of the three
undefined modes against Jinja2's ``Undefined``, ``StrictUndefined`` and
``DebugUndefined``: a lookup that misses on a DEFINED value is an undefined
(empty, raising when printed strictly, or its ``DebugUndefined`` text); reading
anything off an undefined raises UndefinedError in every mode, which
``items[1:][9].x`` did not (it rendered empty); any other error a lookup raises
(a property raising ValueError) is the render's error.

Constants fold as Jinja2 folds them
-----------------------------------
An output made only of constants is evaluated as Jinja2 evaluates it at
compile time, through the lenient item lookup: ``{{ 3[1:] }}`` renders empty
there and here (it raised TypeError here), while a slice of a VARIABLE holding
3, or of a constant in a ``{% set %}`` or an ``{% if %}``, stays the plain
subscript's TypeError.

Markup's methods return markup
------------------------------
markupsafe's ``Markup`` overrides the ``str`` methods that keep the text
(``strip``, ``upper``, ``replace``, ``split``, ``format``…) to return
``Markup``, escaping the plain text they bring in; SafeText overrides exactly
that set, so ``m().strip()`` of a macro's output is not escaped a second time,
``replace``/``center``/``join``/``format`` escape their arguments, and
``count``/``find``/``startswith`` answer as ``str`` does.

Memory: small literal templates, one at a time; well under 64 MB.
"""

import jinja2
import markupsafe
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)

from hyperdjango.templating import TemplateEngine, _fnv1a_64
from hyperdjango.testkit import check, finish, run_main

PLAIN = TemplateEngine(autoescape=False, auto_reload=False)
ESCAPING = TemplateEngine(autoescape=True, auto_reload=False)
JINJA_PLAIN = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference
JINJA_ESCAPING = jinja2.Environment(autoescape=True)


def _greeting() -> str:
    return "hello"


CONTEXT: dict[str, object] = {
    "items": [1, 2, 3, 4, 5],
    "job": {"created": "2026-11-04T12:34:56.789", "tags": ["a", "b", "c"]},
    "f": _greeting,
    "x": 1,
    "n": 2,
    "xs": [1, 3],
    "s": "abcdef",
    "d": {"a": 1},
    "nothing": None,
    "messages": [{"role": "system", "content": "hello world"}, {"role": "user"}],
}

#: Shapes that were refused (or silently dropped), each rendered by Jinja2.
FORMERLY_REFUSED: tuple[str, ...] = (
    # A string literal — the dropped-slice regression.
    "{{ 'abc'[1:] }}",
    "{{ 'abcdef'[1:4] }}",
    '{{ "abc"[::-1] }}',
    "{{ 'abc'[1:] ~ 'x' }}",
    # A call.
    "{{ f()[1:] }}",
    "{{ f()[:-1] }}",
    "{{ s.upper()[2:] }}",
    # A grouped expression.
    "{{ (job['created'] or '')[:19] }}",
    "{{ (job['missing'] or '')[:19] }}",
    "{{ (job.created)[:4] }}",
    "{{ (items + [6, 7])[4:] }}",
    "{{ ('a' ~ s)[:3] }}",
    # A filter's result.
    "{{ (items|list)[1:] }}",
    "{{ (s|upper)[2:4] }}",
    "{{ (items|reverse|list)[:2] }}",
    # A list literal.
    "{{ [1, 2, 3][::2] }}",
    "{{ [1, 2, 3, 4][1:3] }}",
    "{{ (1, 2, 3)[1:] }}",
    # Negative and step bounds.
    "{{ items[-2:] }}",
    "{{ items[:-2] }}",
    "{{ items[::-1] }}",
    "{{ items[::2] }}",
    "{{ items[4:0:-2] }}",
    "{{ items[-1:-4:-1] }}",
    # Bounds that are expressions.
    "{{ items[:n + 1] }}",
    "{{ items[n * 2 - 3:] }}",
    "{{ items[x if n else 0:] }}",
    "{{ items[:items|length - 1] }}",
    "{{ items[:'x'|length] }}",
    "{{ items[:{'a': 1}|length] }}",
    "{{ items[: 1 if x else 2] }}",
    "{{ items[:(x + 1)] }}",
    # A subscript inside a bound.
    "{{ items[:xs[0]] }}",
    "{{ items[xs[0]:xs[1]] }}",
    "{{ items[:items[0]] }}",
    "{{ items[:d['a']] }}",
    "{{ items[job.tags|length:] }}",
    "{{ items[:xs[-1:][0]] }}",
    # None bounds, written and omitted.
    "{{ items[None:3] }}",
    "{{ items[none:none] }}",
    "{{ items[1:None:None] }}",
    "{{ items[ : ] }}",
    "{{ items[::] }}",
    # A slice of a slice, and what follows one.
    "{{ items[1:][::-1] }}",
    "{{ items[1:4][1:] }}",
    "{{ (items[1:])[1:] }}",
    "{{ items[1:][0] }}",
    "{{ items[1:].x }}",
    "{{ items[1:]|length }}",
    "{{ items[1:]|join(',') }}",
    "{{ -items[0:1][0] }}",
    "{{ items[:2] == [1, 2] }}",
    # A variable path into a mapping, then sliced.
    "{{ messages[0]['content'][:5] }}",
    "{{ messages[0].content[6:] }}",
    "{{ job.tags[1:] }}",
    "{{ job['tags'][::-1] }}",
)

#: A variable-path slice inside the statement forms that read one.
IN_STATEMENTS: tuple[str, ...] = (
    "{% for i in items[1:3] %}{{ i }}{% endfor %}",
    "{% for i in items[::-1] %}{{ i }}{% endfor %}",
    "{% for i in 'abc'[1:] %}{{ i }}{% endfor %}",
    "{% set t = items[2:] %}{{ t }}",
    "{% set t = f()[1:3] %}{{ t }}",
    "{% if items[1:] %}y{% endif %}",
    "{% if 'abc'[3:] %}y{% else %}n{% endif %}",
    "{{ items|join(s[0:1]) }}",
    "{{ items[1:]|join(s[:1]) }}",
    "{{ ','.join(xs[::-1]|map('string')) }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(items[1:3]) }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m('abc'[1:]) }}",
    "{% macro m(a=items[3:]) %}{{ a }}{% endmacro %}{{ m() }}",
    "{% for m in messages[1:] %}{{ m.role }}{% endfor %}",
    "{% for m in messages[::-1] %}{{ m.role }}{% endfor %}",
)

#: Under autoescape a slice of escaped-safe markup stays markup.
ESCAPED: tuple[str, ...] = (
    "{{ '<b>'[1:] }}",
    "{{ s[1:] }}",
    "{% macro m() %}<b>x</b>{% endmacro %}{{ m()[1:] }}",
    "{{ ('<i>' ~ s)[:4] }}",
)

#: What the subscript raises is the render's error, in both engines: (source,
#: exception class name).
RAISES: tuple[tuple[str, str], ...] = (
    ("{{ d[1:] }}", "KeyError"),
    ("{{ items['a':] }}", "TypeError"),
    ("{{ items[:undefined] }}", "TypeError"),
    ("{{ items[::nope] }}", "TypeError"),
    ("{{ x[1:] }}", "TypeError"),
    ("{{ missing[1:] }}", "UndefinedError"),
    ("{{ missing.y[1:] }}", "UndefinedError"),
    ("{{ nothing[1:] }}", "TypeError"),
)


def _ours(engine: TemplateEngine, source: str) -> str:
    try:
        return engine.render_string(source, dict(CONTEXT))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the refusal is the outcome under test; its text is compared.
        return f"ERR {type(exc).__name__}: {exc}"


def _theirs(env: jinja2.Environment, source: str) -> str:
    try:
        return env.from_string(source).render(**CONTEXT)
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        return f"ERR {type(exc).__name__}: {exc}"


def test_formerly_refused_shapes_render_what_jinja2_renders() -> None:
    for source in FORMERLY_REFUSED + IN_STATEMENTS:
        want = _theirs(JINJA_PLAIN, source)
        got = _ours(PLAIN, source)
        check(
            f"{source} renders {want!r}",
            not want.startswith("ERR ") and got == want,
            f"ours={got!r} jinja2={want!r}",
        )


def test_dropped_slice_regression() -> None:
    """``'abc'[1:]`` slices; it used to render the literal untouched."""
    got = _ours(PLAIN, "{{ 'abc'[1:] }}")
    check("'abc'[1:] renders bc, not abc", got == "bc", f"-> {got!r}")


def test_autoescape_keeps_a_sliced_markup_safe() -> None:
    for source in ESCAPED:
        want = _theirs(JINJA_ESCAPING, source)
        got = _ours(ESCAPING, source)
        check(
            f"[autoescape] {source} renders {want!r}",
            not want.startswith("ERR ") and got == want,
            f"ours={got!r} jinja2={want!r}",
        )


def test_slice_errors_are_the_subscripts() -> None:
    for source, error in RAISES:
        want = _theirs(JINJA_PLAIN, source)
        got = _ours(PLAIN, source)
        check(
            f"Jinja2 raises {error} for {source}", want.startswith(f"ERR {error}"), want
        )
        check(f"{source} raises {error}", error in got and got.startswith("ERR "), got)
    # The interpreter's own wording for a bound with no __index__, both engines.
    for source in ("{{ items['a':] }}", "{{ items[:undefined] }}"):
        want = _theirs(JINJA_PLAIN, source)
        got = _ours(PLAIN, source)
        check(f"{source} raises Jinja2's message", got == want, f"{got!r} vs {want!r}")


def test_a_fourth_part_is_refused_at_compile() -> None:
    for source, offset in (
        ("{{ items[1:2:3:4] }}", 11),
        ("{{ items[:::] }}", 8),
        ("{{ 'abc'[::1:] }}", 9),
    ):
        try:
            _template_compile(source, "<slice-parity>")
            message = ""
        except Exception as exc:  # noqa: BLE001
            # blind-except: the compile refusal's text is the outcome under test.
            message = str(exc)
        check(
            f"{source} is refused at compile",
            "TemplateSyntaxError" in message and "at most three parts" in message,
            message[:200],
        )
        check(
            f"{source} names offset {offset}",
            f"at offset {offset} of the expression" in message,
            message[:200],
        )
        check(
            f"Jinja2 refuses {source} too",
            _theirs(JINJA_PLAIN, source).startswith("ERR TemplateSyntaxError"),
        )


def test_slices_survive_the_bytecode_cache() -> None:
    source = (
        "{{ 'abc'[1:] }}|{{ items[1:3] }}|{{ items[::-1] }}|{{ f()[1:] }}|"
        "{{ (job['created'] or '')[:10] }}|{{ items[:xs[0] + 1] }}|"
        "{{ [1, 2, 3][::2] }}|{{ items[None:2] }}|{{ items[1:][::-1] }}|"
        "{% for i in items[3:] %}{{ i }}{% endfor %}|{% set t = s[2:] %}{{ t }}"
    )
    want = _theirs(JINJA_PLAIN, source)
    capsule = _template_compile(source, "<slice-parity>")
    artifact = _template_serialize(capsule, source)
    check(
        "a template of slices serializes",
        isinstance(artifact, bytes) and len(artifact) > 0,
    )
    restored = _template_deserialize(artifact, _fnv1a_64(source.encode()))
    check("a template of slices deserializes", restored is not None)
    if restored is None:
        return
    raw = _template_render(restored, dict(CONTEXT))
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    check(
        "the cached slices render what Jinja2 renders",
        text == want,
        f"{text!r} vs {want!r}",
    )


#: The serialized ordinals of `ExprType.func_call` and `ExprType.slice_expr`
#: (zig/src/template_engine.zig), and one past the last variant.
FUNC_CALL_ORDINAL = 22
SLICE_EXPR_ORDINAL = 32
PAST_LAST_ORDINAL = 33


def _retyped_call(source: str, new_type: int) -> tuple[bytes, int]:
    """``source``'s artifact with its one call node's type byte replaced.

    An expression is written as presence, type, comparison, negate, then the
    integer and float values; a call's are zero, which makes the 20-byte run
    unique in a template holding one call.
    """
    capsule = _template_compile(source, "<slice-parity>")
    artifact = _template_serialize(capsule, source)
    marker = bytes([1, FUNC_CALL_ORDINAL, 0, 0]) + bytes(16)
    check(f"{source} holds exactly one call node", artifact.count(marker) == 1)
    at = artifact.index(marker) + 1
    retyped = artifact[:at] + bytes([new_type]) + artifact[at + 1 :]
    return retyped, _fnv1a_64(source.encode())


def test_cached_slice_shapes_are_validated() -> None:
    """A cached slice holds a target and exactly three bounds, or is refused."""
    three, three_hash = _retyped_call("{{ q(1, 2, 3) }}", SLICE_EXPR_ORDINAL)
    restored = _template_deserialize(three, three_hash)
    check("a call retyped into a three-bound slice loads", restored is not None)
    if restored is not None:
        raw = _template_render(restored, {"q": list(range(10))})
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        check(
            "it renders q[1:2:3]", text == str(list(range(10))[1:2:3]), f"-> {text!r}"
        )
    two, two_hash = _retyped_call("{{ q(1, 2) }}", SLICE_EXPR_ORDINAL)
    check(
        "a slice with two bounds is refused whole",
        _template_deserialize(two, two_hash) is None,
    )
    four, four_hash = _retyped_call("{{ q(1, 2, 3, 4) }}", SLICE_EXPR_ORDINAL)
    check(
        "a slice with four bounds is refused whole",
        _template_deserialize(four, four_hash) is None,
    )
    past, past_hash = _retyped_call("{{ q(1, 2, 3) }}", PAST_LAST_ORDINAL)
    check(
        "an expression type past the last variant is still refused",
        _template_deserialize(past, past_hash) is None,
    )


class _Record:
    """An object with an attribute, and a property whose read raises."""

    a = 1

    @property
    def boom(self) -> str:
        raise ValueError("boom")


LOOKUP_CONTEXT: dict[str, object] = {
    "items": [1, 2, 3],
    "d": {"a": 1},
    "s": "abc",
    "x": 1,
    "nothing": None,
    "o": _Record(),
    "f": _greeting,
}

#: Lookups, compared against Jinja2 in all three undefined modes.
LOOKUPS: tuple[str, ...] = (
    # A miss on a defined value is an undefined.
    "{{ items[9] }}",
    "{{ d['missing'] }}",
    "{{ d.missing }}",
    "{{ items[1:][9] }}",
    "{{ items[1:].x }}",
    "{{ x.y }}",
    "{{ x[0] }}",
    "{{ s[9] }}",
    "{{ nothing.x }}",
    "{{ nothing[0] }}",
    "{{ items.x }}",
    "{{ items['a'] }}",
    "{{ o.b }}",
    "{{ (d).missing }}",
    "{{ f().x }}",
    "{{ [1][5] }}",
    "{{ {'a': 1}.b }}",
    "{{ {'a': 1}['b'] }}",
    "{{ (1, 2)[1:][5] }}",
    "{{ (items[9]) }}",
    "{{ x if false else d.missing }}",
    # Reading off that undefined raises, in every mode.
    "{{ items[9].x }}",
    "{{ items[1:][9].x }}",
    "{{ items[1:][9][0] }}",
    "{{ items[1:].x.y }}",
    "{{ d.missing.x }}",
    "{{ d['missing']['y'] }}",
    "{{ (d).missing.x }}",
    "{{ f().x.y }}",
    "{{ [1][5].x }}",
    "{{ items[9][1:] }}",
    "{{ d.missing[1:] }}",
    "{{ items[9]() }}",
    "{{ missing.x }}",
    "{{ missing[0] }}",
    "{{ missing[1:] }}",
    "{{ (missing).x }}",
    # A property that raises is the render's error, not an undefined.
    "{{ o.boom }}",
    "{{ (o).boom }}",
    "{{ o['boom'] }}",
    # The undefined answers the questions that do not read off it.
    "{{ items[9] is defined }}",
    "{{ items[1:][9] is defined }}",
    "{{ d.missing is defined }}",
    "{{ items[1:][9] is undefined }}",
    "{{ items[9]|default('z') }}",
    "{{ items[1:][9]|default('z') }}",
)

#: Lookups whose undefined is printed in silent and debug mode, where strict
#: mode differs from Jinja2 for a reason that is not the lookup's: the engine's
#: strict undefined is falsy, concatenates and iterates where StrictUndefined
#: raises (the same holds for a missing NAME).
LOOKUPS_NOT_STRICT: tuple[str, ...] = (
    "{{ (items[9] or 'q') }}",
    "{% if items[9] %}y{% else %}n{% endif %}",
    "{% for i in items[1:][9] %}{{ i }}{% endfor %}",
)

#: All-constant outputs Jinja2 folds, and the shapes it does not, in every
#: mode.
FOLDED: tuple[str, ...] = (
    "{{ 3[1:] }}",
    "{{ (3)[1:] }}",
    "{{ none[1:] }}",
    "{{ true[1:] }}",
    "{{ 3.5[1:2] }}",
    "{{ {'a': 1}[1:] }}",
    "{{ 3[1:] if true else 1 }}",
    "{{ 3[1:] is defined }}",
    "{{ [1, 2][1:] }}",
    "{{ 'abc'[1:] }}",
    # The fold itself fails — the undefined is negated — so the subscript's
    # TypeError stands.
    "{{ -3[1:] }}",
    # Not a lookup miss: the fold fails and the run-time error stands.
    "{{ 'abc'[::0] }}",
    # Not all constants, or not an output: the plain subscript's TypeError.
    "{{ 3[:x] }}",
    "{{ x[1:] }}",
    "{% set v = 3[1:] %}[{{ v }}]",
    "{% if 3[1:] %}y{% else %}n{% endif %}",
)

#: Folded outputs whose undefined is CONSUMED in silent mode, where strict and
#: debug mode differ from Jinja2 for the reason `LOOKUPS_NOT_STRICT` gives.
FOLDED_SILENT_ONLY: tuple[str, ...] = (
    "{{ 3[1:] ~ 'x' }}",
    "{{ 3[1:]|length }}",
)

JINJA_UNDEFINED: dict[str, type[jinja2.Undefined]] = {
    "silent": jinja2.Undefined,
    "strict": jinja2.StrictUndefined,
    "debug": jinja2.DebugUndefined,
}


def _outcome(text: str) -> str:
    """A render's text, or the class of what it raised.

    The engine raises every template refusal as RuntimeError naming the
    reference's class first (``UndefinedError: ...``); a Python error the
    template ran into keeps its own class.
    """
    if not text.startswith("ERR "):
        return text
    name, _, message = text[4:].partition(": ")
    if name == "RuntimeError" and message.startswith("UndefinedError: "):
        return "raises UndefinedError"
    return f"raises {name}"


def _lookup_pair(mode: str, source: str) -> tuple[str, str]:
    env = jinja2.Environment(undefined=JINJA_UNDEFINED[mode])  # noqa: S701 - parity reference
    engine = TemplateEngine(autoescape=False, auto_reload=False, undefined=mode)
    try:
        want = env.from_string(source).render(**LOOKUP_CONTEXT)
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        want = f"ERR {type(exc).__name__}: {exc}"
    try:
        got = engine.render_string(source, dict(LOOKUP_CONTEXT))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the refusal is the outcome under test.
        got = f"ERR {type(exc).__name__}: {exc}"
    return want, got


def _check_against_jinja2(mode: str, sources: tuple[str, ...]) -> None:
    for source in sources:
        want, got = _lookup_pair(mode, source)
        check(
            f"[{mode}] {source} -> {_outcome(want)!r}",
            _outcome(got) == _outcome(want),
            f"ours={got!r} jinja2={want!r}",
        )


def test_lookups_follow_jinja2_in_every_mode() -> None:
    for mode in ("silent", "strict", "debug"):
        _check_against_jinja2(mode, LOOKUPS)
    for mode in ("silent", "debug"):
        _check_against_jinja2(mode, LOOKUPS_NOT_STRICT)


def test_a_read_off_a_lookups_undefined_raises() -> None:
    """The F14 case: what follows a lenient subscript is no longer lenient."""
    for mode in ("silent", "strict", "debug"):
        _, got = _lookup_pair(mode, "{{ items[1:][9].x }}")
        check(
            f"[{mode}] items[1:][9].x raises UndefinedError",
            _outcome(got) == "raises UndefinedError",
            got,
        )


def test_strict_messages_are_jinja2s() -> None:
    """StrictUndefined's message names what was missing on what."""
    for source in (
        "{{ items[9] }}",
        "{{ d.missing }}",
        "{{ items[1:][9] }}",
        "{{ o.b }}",
        "{{ nothing.x }}",
        "{{ missing }}",
        "{{ items[1:][9].x }}",
        "{{ d['missing']['y'] }}",
    ):
        want, got = _lookup_pair("strict", source)
        message = want.partition(": ")[2]
        check(
            f"[strict] {source} says {message!r}",
            got.endswith(f"UndefinedError: {message}"),
            f"ours={got!r} jinja2={want!r}",
        )


def test_constant_outputs_fold_as_jinja2_folds_them() -> None:
    for mode in ("silent", "strict", "debug"):
        _check_against_jinja2(mode, FOLDED)
    _check_against_jinja2("silent", FOLDED_SILENT_ONLY)


#: A macro whose output, under autoescape, is markup with a tag and padding.
MARKUP_MACRO = "{% macro m() %} <b>x</b> {% endmacro %}"
#: Markup holding format fields, for `format` / `format_map`.
FORMAT_MACRO = (
    "{% macro fm() %}<i>{0}|{0!s}|{1[k]}|{2:>3}|{2.real}|{n}</i>{% endmacro %}"
)
MAP_MACRO = "{% macro mm() %}<i>{a}|{b[c]}</i>{% endmacro %}"

MARKUP_CONTEXT: dict[str, object] = {
    "x": "<s>",
    "y": "<b>",
    "table": {"k": "<k>"},
    "mapping": {"a": "<a>", "b": {"c": "&"}},
    "seps": ["<", ">"],
    "trans": {60: 91},
}

#: Methods of a macro's markup, each rendered under autoescape by both.
MARKUP_METHODS: tuple[str, ...] = (
    "m().strip()",
    "m().lstrip()",
    "m().rstrip()",
    "m().upper()",
    "m().lower()",
    "m().title()",
    "m().capitalize()",
    "m().swapcase()",
    "m().casefold()",
    "m().expandtabs()",
    "m().zfill(12)",
    "m().removeprefix(' ')",
    "m().removesuffix(' ')",
    "m().translate(trans)",
    "m().strip().title()",
    "m().replace('x', '<i>')",
    "m().replace('x', y)",
    "m().replace('x', m())",
    "m().rjust(14)",
    "m().center(13)",
    "m().center(15, '<')",
    "m().ljust(14, '&')",
    "m().join(seps)",
    "m().join([m(), x])",
    "m().split()[0]",
    "m().rsplit()[1]",
    "m().splitlines()[0]",
    "m().split('x')[1]",
    "m().partition('x')[0]",
    "m().rpartition('x')[2]",
    "m()[1]",
    "m()[1:4]",
    "m().format()",
    "m().strip() ~ x",
    # Not overridden by Markup: answered as str answers.
    "m().count('b')",
    "m().find('b')",
    "m().startswith(' ')",
    "m().isupper()",
    # A plain string's methods stay plain.
    "x.strip()",
    "x.upper()",
)

#: `format` / `format_map` escape every value formatted in.
MARKUP_FORMATS: tuple[str, ...] = (
    FORMAT_MACRO + "{{ fm().format(x, table, 7, n=y) }}",
    FORMAT_MACRO + "{{ fm().format(m(), table, 7, n=m()) }}",
    MAP_MACRO + "{{ mm().format_map(mapping) }}",
)


def _markup_pair(source: str) -> tuple[str, str]:
    env = jinja2.Environment(autoescape=True)
    engine = TemplateEngine(autoescape=True, auto_reload=False)
    try:
        want = env.from_string(source).render(**MARKUP_CONTEXT)
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        want = f"ERR {type(exc).__name__}: {exc}"
    try:
        got = engine.render_string(source, dict(MARKUP_CONTEXT))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the refusal is the outcome under test.
        got = f"ERR {type(exc).__name__}: {exc}"
    return want, got


def test_markup_methods_return_markup() -> None:
    sources = tuple(
        MARKUP_MACRO + "{{ " + expr + " }}" for expr in MARKUP_METHODS
    ) + tuple(MARKUP_MACRO + source for source in MARKUP_FORMATS)
    for source in sources:
        want, got = _markup_pair(source)
        check(
            f"[autoescape] {source[len(MARKUP_MACRO) :]} -> {want!r}",
            _outcome(got) == _outcome(want),
            f"ours={got!r} jinja2={want!r}",
        )


def test_safetext_overrides_exactly_markups_methods() -> None:
    """The overridden set is markupsafe's, and nothing else is."""
    seen: list[type[str]] = []

    def grab(value: str) -> str:
        seen.append(type(value))
        return ""

    engine = TemplateEngine(autoescape=True, auto_reload=False)
    engine.render_string(MARKUP_MACRO + "{{ grab(m()) }}", {"grab": grab})
    check("a macro's output reaches a callable as markup", len(seen) == 1)
    if not seen:
        return
    safe_text = seen[0]
    ours = {name for name in vars(safe_text) if not name.startswith("__")}
    theirs = {
        name
        for name in vars(markupsafe.Markup)
        if not name.startswith("__") and name in vars(str)
    }
    check(
        "SafeText overrides markupsafe's str methods, and only those",
        ours == theirs,
        f"extra={sorted(ours - theirs)} missing={sorted(theirs - ours)}",
    )


def main() -> int:
    test_formerly_refused_shapes_render_what_jinja2_renders()
    test_dropped_slice_regression()
    test_autoescape_keeps_a_sliced_markup_safe()
    test_slice_errors_are_the_subscripts()
    test_a_fourth_part_is_refused_at_compile()
    test_slices_survive_the_bytecode_cache()
    test_cached_slice_shapes_are_validated()
    test_lookups_follow_jinja2_in_every_mode()
    test_a_read_off_a_lookups_undefined_raises()
    test_strict_messages_are_jinja2s()
    test_constant_outputs_fold_as_jinja2_folds_them()
    test_markup_methods_return_markup()
    test_safetext_overrides_exactly_markups_methods()
    return finish()


if __name__ == "__main__":
    run_main(main)
