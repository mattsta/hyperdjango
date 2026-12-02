"""
``__in`` / ``__range`` right-hand sides that are not list/tuple/set.

The compiled-SQL cache keys a filter value by ``where.value_shape()``, which
only inspects list/tuple/set/frozenset contents. ``InLookup.to_node`` meanwhile
calls ``list(value)`` and picks among four templates with DIFFERENT bind-param
counts (``FALSE`` / ``= ANY($n)`` / ``(= ANY($n) OR IS NULL)`` / ``IS NULL``).
A generator, ``dict_keys``, ``range`` or ``map`` object therefore used to hash
as a plain scalar and inherit whatever template the previous query of that
shape had compiled — and a one-shot iterator was consumed twice besides.

These tests pin the fix: every such right-hand side is materialized to a list
exactly once, at the filter()/exclude()/Q entry point, so the shape is always
computed on the same values the template is built from.

# hyper-test: unit
"""

import sys
import traceback

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.expressions import Q
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Model
from hyperdjango.query import _normalize_q, clear_compiled_cache
from hyperdjango.where import materialize_lookup_value


class InIterableProbe(TimestampMixin, Model):
    id: int | None = None
    tag: str | None = None
    num: int | None = None

    class Meta:
        table = "orm_in_iterable_probe"


# The four content shapes __in compiles differently.
SHAPES: dict[str, list[str | None]] = {
    "empty": [],
    "no_none": ["a", "b"],
    "some_none": ["a", None],
    "all_none": [None, None],
}


def _iter_form(values: list[str | None]):
    return iter(list(values))


def _keys_form(values: list[str | None]):
    return dict.fromkeys(values).keys()


def _map_form(values: list[str | None]):
    return map(lambda v: v, list(values))


ITERABLE_FORMS = {
    "generator": _iter_form,
    "dict_keys": _keys_form,
    "map": _map_form,
}


def _compiled(qs):
    c = qs.to_sql()
    return (c.sql, c.params)


def _norm_params(params: list) -> list:
    """Order-insensitive view of bind params (set inputs have no fixed order)."""
    return [sorted(p, key=repr) if isinstance(p, list) else p for p in params]


# ---------------------------------------------------------------------------
# 1. list-vs-iterable parity for every shape, in BOTH orders
# ---------------------------------------------------------------------------


def test_filter_parity_iterable_first():
    """Iterable form compiled FIRST must produce the same SQL as the list form."""
    for shape, values in SHAPES.items():
        for form_name, make in ITERABLE_FORMS.items():
            clear_compiled_cache()
            got = _compiled(InIterableProbe.objects.filter(tag__in=make(values)))
            want = _compiled(InIterableProbe.objects.filter(tag__in=list(values)))
            assert got == want, f"{shape}/{form_name}: {got} != {want}"


def test_filter_parity_list_first():
    """List form compiled FIRST must not poison the iterable form's cache slot."""
    for shape, values in SHAPES.items():
        for form_name, make in ITERABLE_FORMS.items():
            clear_compiled_cache()
            want = _compiled(InIterableProbe.objects.filter(tag__in=list(values)))
            got = _compiled(InIterableProbe.objects.filter(tag__in=make(values)))
            assert got == want, f"{shape}/{form_name}: {got} != {want}"


def test_cache_collision_across_shapes():
    """Every ordered pair of shapes: the second query must still be correct.

    This is the exact failure mode — a non-empty-with-None iterable compiled a
    template with one bind param, then an empty iterable reused it with zero
    params, emitting a statement that references ``$1`` with nothing bound.
    """
    clear_compiled_cache()
    expected = {}
    for shape, values in SHAPES.items():
        clear_compiled_cache()
        expected[shape] = _compiled(
            InIterableProbe.objects.filter(tag__in=list(values))
        )

    clear_compiled_cache()
    for first, first_vals in SHAPES.items():
        for second, second_vals in SHAPES.items():
            for form_name, make in ITERABLE_FORMS.items():
                _compiled(InIterableProbe.objects.filter(tag__in=make(first_vals)))
                got = _compiled(
                    InIterableProbe.objects.filter(tag__in=make(second_vals))
                )
                assert got == expected[second], (
                    f"{first}->{second}/{form_name}: {got} != {expected[second]}"
                )


def test_empty_iterable_never_binds_a_param():
    """An empty iterable compiles to ``FALSE`` with zero bind params."""
    for form_name, make in ITERABLE_FORMS.items():
        clear_compiled_cache()
        # Poison the cache with a one-param template of the same raw shape.
        _compiled(InIterableProbe.objects.filter(tag__in=make(["a", None])))
        sql, params = _compiled(InIterableProbe.objects.filter(tag__in=make([])))
        assert "FALSE" in sql, f"{form_name}: {sql}"
        assert "$1" not in sql, f"{form_name}: {sql}"
        assert params == [], f"{form_name}: {params}"


def test_iterator_is_not_consumed_twice():
    """A one-shot iterator must survive template build + param collection."""
    clear_compiled_cache()
    sql, params = _compiled(InIterableProbe.objects.filter(tag__in=iter(["a", "b"])))
    assert params == [["a", "b"]], params
    assert "= ANY($1)" in sql, sql


def test_range_lookup_accepts_an_iterable():
    """``__range`` with a generator binds both endpoints."""
    clear_compiled_cache()
    sql, params = _compiled(InIterableProbe.objects.filter(num__range=iter([1, 9])))
    assert params == [1, 9], params
    assert "BETWEEN $1 AND $2" in sql, sql


def test_range_via_dict_keys():
    clear_compiled_cache()
    keys = dict.fromkeys([3, 7]).keys()
    sql, params = _compiled(InIterableProbe.objects.filter(num__range=keys))
    assert params == [3, 7], params


def test_range_object_as_in_rhs():
    """``range`` is re-iterable but is not a sequence value_shape() inspects."""
    clear_compiled_cache()
    want = _compiled(InIterableProbe.objects.filter(num__in=[1, 2, 3]))
    clear_compiled_cache()
    got = _compiled(InIterableProbe.objects.filter(num__in=range(1, 4)))
    assert got == want, f"{got} != {want}"

    clear_compiled_cache()
    want_empty = _compiled(InIterableProbe.objects.filter(num__in=[]))
    got_empty = _compiled(InIterableProbe.objects.filter(num__in=range(0)))
    assert got_empty == want_empty, f"{got_empty} != {want_empty}"


# ---------------------------------------------------------------------------
# 2. exclude() / Q() NULL-demotion variant
# ---------------------------------------------------------------------------


def test_exclude_parity_all_shapes():
    """exclude() picks the NULL-demotion template from the SAME contents."""
    for shape, values in SHAPES.items():
        for form_name, make in ITERABLE_FORMS.items():
            clear_compiled_cache()
            got = _compiled(InIterableProbe.objects.exclude(tag__in=make(values)))
            want = _compiled(InIterableProbe.objects.exclude(tag__in=list(values)))
            assert got == want, f"{shape}/{form_name}: {got} != {want}"


def test_exclude_some_none_skips_demotion():
    """An iterable containing None must NOT gain a second ``OR tag IS NULL``."""
    clear_compiled_cache()
    sql, _ = _compiled(InIterableProbe.objects.exclude(tag__in=iter(["a", None])))
    assert sql.count('"tag" IS NULL') == 1, sql


def test_exclude_no_none_demotes():
    clear_compiled_cache()
    sql, _ = _compiled(InIterableProbe.objects.exclude(tag__in=iter(["a", "b"])))
    assert 'OR "tag" IS NULL' in sql, sql


def test_q_leaf_materialized():
    """A Q() leaf carrying an iterable is normalized at filter() entry."""
    for shape, values in SHAPES.items():
        clear_compiled_cache()
        got = _compiled(InIterableProbe.objects.filter(Q(tag__in=iter(list(values)))))
        want = _compiled(InIterableProbe.objects.filter(Q(tag__in=list(values))))
        assert got == want, f"{shape}: {got} != {want}"


def test_nested_q_leaf_materialized():
    clear_compiled_cache()
    got = _compiled(
        InIterableProbe.objects.filter(Q(tag__in=iter(["a"])) | Q(num__in=range(2)))
    )
    want = _compiled(
        InIterableProbe.objects.filter(Q(tag__in=["a"]) | Q(num__in=[0, 1]))
    )
    assert got == want, f"{got} != {want}"


def test_negated_q_leaf_materialized():
    clear_compiled_cache()
    got = _compiled(InIterableProbe.objects.filter(~Q(tag__in=iter([]))))
    want = _compiled(InIterableProbe.objects.filter(~Q(tag__in=[])))
    assert got == want, f"{got} != {want}"


def test_q_without_iterables_is_not_copied():
    """The common case must not pay for a tree rebuild."""
    q = Q(tag="a") & Q(num__in=[1, 2])
    assert _normalize_q(q, InIterableProbe.objects) is q


# ---------------------------------------------------------------------------
# 3. materialize_lookup_value unit behavior
# ---------------------------------------------------------------------------


def test_materialize_leaves_scalars_alone():
    for key, value in [
        ("tag", "a"),
        ("num__gt", 5),
        ("tag__isnull", True),
        ("tag__contains", "ab"),
        ("num", None),
    ]:
        assert materialize_lookup_value(key, value) is value, key


def test_materialize_leaves_sequences_alone():
    for value in ([1, 2], (1, 2), {1, 2}, frozenset({1, 2}), "ab", b"ab"):
        assert materialize_lookup_value("num__in", value) is value, repr(value)


def test_materialize_leaves_non_in_iterables_alone():
    gen = iter([1, 2])
    assert materialize_lookup_value("num__gt", gen) is gen


def test_materialize_leaves_queryset_alone():
    sub = InIterableProbe.objects.values("id")
    assert materialize_lookup_value("num__in", sub) is sub


def test_subquery_in_still_compiles_to_a_subselect():
    clear_compiled_cache()
    sub = InIterableProbe.objects.filter(tag="a").values("id")
    sql, _ = _compiled(InIterableProbe.objects.filter(num__in=sub))
    assert "IN (SELECT" in sql, sql


# ---------------------------------------------------------------------------
# 4. Hypothesis property: every container form agrees with the list form
# ---------------------------------------------------------------------------

_contents = st.lists(
    st.one_of(st.integers(min_value=-50, max_value=50), st.none()),
    min_size=0,
    max_size=6,
    unique_by=repr,
)


@given(values=_contents)
@settings(max_examples=150, deadline=None)
def test_property_container_forms_agree(values):
    """list / tuple / set / generator / dict_keys all compile identically."""
    clear_compiled_cache()
    base_sql, base_params = _compiled(
        InIterableProbe.objects.filter(num__in=list(values))
    )
    base_params = _norm_params(base_params)

    forms = [
        tuple(values),
        set(values),
        frozenset(values),
        iter(list(values)),
        dict.fromkeys(values).keys(),
        map(lambda v: v, list(values)),
    ]
    for form in forms:
        sql, params = _compiled(InIterableProbe.objects.filter(num__in=form))
        assert sql == base_sql, f"{type(form).__name__}: {sql} != {base_sql}"
        assert _norm_params(params) == base_params, (
            f"{type(form).__name__}: {params} != {base_params}"
        )


@given(values=_contents)
@settings(max_examples=100, deadline=None)
def test_property_exclude_container_forms_agree(values):
    clear_compiled_cache()
    base_sql, base_params = _compiled(
        InIterableProbe.objects.exclude(num__in=list(values))
    )
    base_params = _norm_params(base_params)
    for form in (iter(list(values)), dict.fromkeys(values).keys(), set(values)):
        sql, params = _compiled(InIterableProbe.objects.exclude(num__in=form))
        assert sql == base_sql, f"{type(form).__name__}: {sql} != {base_sql}"
        assert _norm_params(params) == base_params


@given(
    a=st.integers(min_value=0, max_value=40),
    n=st.integers(min_value=0, max_value=10),
)
@settings(max_examples=60, deadline=None)
def test_property_range_object_agrees_with_list(a, n):
    clear_compiled_cache()
    r = range(a, a + n)
    want = _compiled(InIterableProbe.objects.filter(num__in=list(r)))
    got = _compiled(InIterableProbe.objects.filter(num__in=r))
    assert got == want, f"range({a},{a + n}): {got} != {want}"


@given(lo=st.integers(-100, 0), hi=st.integers(1, 100))
@settings(max_examples=60, deadline=None)
def test_property_range_lookup_forms_agree(lo, hi):
    clear_compiled_cache()
    want = _compiled(InIterableProbe.objects.filter(num__range=[lo, hi]))
    for form in (iter([lo, hi]), (lo, hi), dict.fromkeys([lo, hi]).keys()):
        got = _compiled(InIterableProbe.objects.filter(num__range=form))
        assert got == want, f"{type(form).__name__}: {got} != {want}"


def run_tests() -> int:
    tests = [
        ("filter parity, iterable first", test_filter_parity_iterable_first),
        ("filter parity, list first", test_filter_parity_list_first),
        ("cache collision across shapes", test_cache_collision_across_shapes),
        ("empty iterable binds no param", test_empty_iterable_never_binds_a_param),
        ("iterator not consumed twice", test_iterator_is_not_consumed_twice),
        ("__range accepts an iterable", test_range_lookup_accepts_an_iterable),
        ("__range via dict_keys", test_range_via_dict_keys),
        ("range object as __in rhs", test_range_object_as_in_rhs),
        ("exclude parity, all shapes", test_exclude_parity_all_shapes),
        ("exclude some-None skips demotion", test_exclude_some_none_skips_demotion),
        ("exclude no-None demotes", test_exclude_no_none_demotes),
        ("Q leaf materialized", test_q_leaf_materialized),
        ("nested Q leaf materialized", test_nested_q_leaf_materialized),
        ("negated Q leaf materialized", test_negated_q_leaf_materialized),
        ("Q without iterables not copied", test_q_without_iterables_is_not_copied),
        ("scalars left alone", test_materialize_leaves_scalars_alone),
        ("sequences left alone", test_materialize_leaves_sequences_alone),
        (
            "non-__in iterables left alone",
            test_materialize_leaves_non_in_iterables_alone,
        ),
        ("queryset rhs left alone", test_materialize_leaves_queryset_alone),
        (
            "subquery __in still a subselect",
            test_subquery_in_still_compiles_to_a_subselect,
        ),
        ("property: container forms agree", test_property_container_forms_agree),
        ("property: exclude forms agree", test_property_exclude_container_forms_agree),
        ("property: range object agrees", test_property_range_object_agrees_with_list),
        ("property: __range forms agree", test_property_range_lookup_forms_agree),
    ]

    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            print(f"  PASS: {name}")
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {exc}")
            traceback.print_exc()
            failed += 1

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"__in iterable materialization: {passed}/{total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_tests())
