"""Validation gate: a request path never copies an object it shares.

On this interpreter a shared object costs a contended reference count per read,
and the platform's answer to that is to pin what lives for the process. There
is a second cost pinning cannot touch, and this gate is about that one: some
operations over a shared container take the CONTAINER'S OWN LOCK, and an
immortal object has a lock like any other.

``scripts/bench_per_thread_primitives_scaling.py`` carries the pairs. Copying a
six-entry dict every thread shares runs at 0.75x across twenty-four threads and
0.65x when the dict is PINNED — pinning makes it no better, which is how you
know the reference count was never what was contending. The identical copy of a
dict each thread owns runs at 4.91x. A frozenset behaves the same way (0.66x
shared), and a TUPLE does not (6.05x), because a tuple has no lock to take.

Three shapes in this codebase were doing it on every request:

* ``cls(**plan.initkwargs)`` in all three ``as_view`` dispatch bodies. A ``**``
  unpack does not pass a mapping through — it copies it — so one registration
  mapping, usually EMPTY, serialised the construction of every view in the
  process.
* ``d = instance.__dict__`` in the three model hydration constructors.
  Materialising a fresh instance's dictionary takes a reference on the shared
  keys object the CLASS owns, which is one word shared by every thread holding
  an instance of that model.
* ``set(cls.__dhi_field_names_set__)`` once per hydrated row.

What was expected to be here instead is worth recording, because the plan said
so and the measurement said otherwise. The suspected rule was that storing an
attribute onto a fresh instance of a shared class does not parallelise, since
the keys of a managed instance dictionary belong to the type — so the gate was
to be "a per-request class declares slots". It is not the rule: five stores
onto a fresh instance measure 104 % of this machine's control with a dict, 111 %
with slots, and 111 % through a base's slots from a subclass that declares
none. The bisect row that suggested otherwise was reading an unpinned
module-level dict in the benchmark on every operation. Instance attribute
writes were never the defect, so no class is asked to declare slots for one.

Reverting a fix fails this by name: put the ``**`` unpack back in any dispatch
body, or the ``__dict__`` materialisation back in any hydrator, and its case
fails naming the function and the line.
"""

import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent

#: ``(module path, function name)`` for every body that runs per request and
#: builds the per-request object from a plan decided at registration. None of
#: them may unpack a mapping reached as an attribute — that mapping belongs to
#: the registration and is shared by every thread the route serves.
DISPATCH_BODIES: tuple[tuple[str, str], ...] = (
    ("hyperdjango/rest.py", "_dispatch_viewset"),
    ("hyperdjango/rest.py", "_dispatch_apiview"),
    ("hyperdjango/views.py", "_dispatch_view"),
    ("hyperdjango/views.py", "_dispatch_view_resolved"),
)

#: The constructors that build a model instance without running ``__init__``.
#: Each fills an ordinary mapping and hands it over; none may reach for an
#: instance's ``__dict__``, because reaching for it materialises it.
HYDRATORS: tuple[tuple[str, str], ...] = (
    ("hyperdjango/models.py", "from_record"),
    ("hyperdjango/models.py", "from_partial_record"),
    ("hyperdjango/models.py", "from_validated_data"),
)

#: ``(module path, class name or "", function name)`` for the organization
#: layer's per-request bodies: the key middleware's hit, the resolver, the
#: principal projection and every compiled guard check. Each reads objects the
#: route's every thread shares — the middleware, its maps, the check records —
#: and may neither unpack one nor copy one with a container constructor.
ORG_REQUEST_BODIES: tuple[tuple[str, str, str], ...] = (
    ("hyperdjango/auth/key_auth.py", "SignedKeyAuth", "__call__"),
    ("hyperdjango/orgs/resolver.py", "OrgResolver", "__call__"),
    ("hyperdjango/orgs/context.py", "", "current_principal"),
    ("hyperdjango/orgs/guard.py", "_MemberCheck", "evaluate"),
    ("hyperdjango/orgs/guard.py", "_RoleCheck", "evaluate"),
    ("hyperdjango/orgs/guard.py", "_PermissionCheck", "evaluate"),
    ("hyperdjango/orgs/guard.py", "_SessionCheck", "evaluate"),
    ("hyperdjango/orgs/guard.py", "_ScopeCheck", "evaluate"),
    ("hyperdjango/orgs/guard.py", "_EntitlementCheck", "evaluate"),
    ("hyperdjango/orgs/plans.py", "", "cached_plan"),
    ("hyperdjango/orgs/plans.py", "", "_fill_front"),
    # The guard framework every guarded route runs, organization or not: the
    # handler @guard returns, the evaluator, the principal check and every
    # compiled built-in requirement.
    ("hyperdjango/guard/decorator.py", "GuardedHandler", "__call__"),
    ("hyperdjango/guard/evaluator.py", "", "evaluate_guard"),
    ("hyperdjango/guard/principals.py", "", "check_principal"),
    ("hyperdjango/guard/requirements.py", "_AuthenticatedCheck", "evaluate"),
    ("hyperdjango/guard/requirements.py", "_StaffCheck", "evaluate"),
    ("hyperdjango/guard/requirements.py", "_GroupCheck", "evaluate"),
    ("hyperdjango/guard/requirements.py", "_PermissionCheck", "evaluate"),
    ("hyperdjango/guard/requirements.py", "_SuperuserCheck", "evaluate"),
    ("hyperdjango/guard/requirements.py", "_APIKeyCheck", "evaluate"),
)

#: The constructors that COPY the container they are handed.
_COPYING_CONSTRUCTORS: frozenset[str] = frozenset({"dict", "set", "frozenset", "list"})


def _function(relative: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse((_ROOT / relative).read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError(f"{relative} no longer defines {name}()")


@pytest.mark.parametrize(("relative", "name"), DISPATCH_BODIES)
def test_a_dispatch_body_unpacks_no_registration_mapping(
    relative: str, name: str
) -> None:
    """``f(**plan.something)`` copies a mapping every thread shares."""
    offenders = [
        (keyword.lineno, ast.unparse(keyword.value))
        for node in ast.walk(_function(relative, name))
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg is None and isinstance(keyword.value, ast.Attribute)
    ]
    assert not offenders, (
        f"{relative}:{name}() unpacks a mapping it reaches as an attribute: "
        f"{offenders}. A ** unpack COPIES the mapping and the copy takes that "
        f"mapping's lock, so one registration mapping serialises every "
        f"dispatch in the process. Decide the constructor at registration "
        f"instead — see hyperdjango.views.view_constructor."
    )


@pytest.mark.parametrize(("relative", "name"), HYDRATORS)
def test_a_hydrator_materialises_no_instance_dict(relative: str, name: str) -> None:
    """Reading ``instance.__dict__`` takes a reference on the shared keys."""
    body = _function(relative, name)
    reached: list[int] = []
    handed_over: list[int] = []
    for node in ast.walk(body):
        if not isinstance(node, ast.Attribute) or node.attr != "__dict__":
            continue
        if isinstance(node.ctx, ast.Store):
            handed_over.append(node.lineno)
        else:
            reached.append(node.lineno)
    assert not reached, (
        f"{relative}:{name}() reads an instance __dict__ at lines {reached}. "
        f"Materialising one takes a reference on the shared keys object the "
        f"CLASS owns — one word every thread holding an instance shares. Fill "
        f"an ordinary mapping and hand it over with instance.__dict__ = d, "
        f"which stores the mapping the instance is given without reading the "
        f"one it does not yet have."
    )
    assert len(handed_over) == 1, (
        f"{relative}:{name}() should hand its mapping to the instance in "
        f"exactly one instance.__dict__ = d; found {len(handed_over)}."
    )


def test_hydration_copies_a_tuple_not_a_shared_frozenset() -> None:
    """A set built from a shared frozenset takes that frozenset's lock."""
    body = _function("hyperdjango/models.py", "from_record")
    read = {
        node.attr
        for node in ast.walk(body)
        if isinstance(node, ast.Attribute) and node.attr.startswith("__dhi_field_names")
    }
    assert "__dhi_field_names_tuple__" in read, (
        "from_record() should build __pydantic_fields_set__ from the field-name "
        f"TUPLE; it reads {sorted(read)}."
    )
    assert "__dhi_field_names_set__" not in read, (
        "from_record() copies the shared frozenset once per hydrated row. A "
        "frozenset copy takes the frozenset's lock (0.66x across twenty-four "
        "threads); the same set built from the tuple beside it runs at 6.05x."
    )


def _method(
    relative: str, class_name: str, name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """A function in ``relative`` — a method of ``class_name``, or a module
    function when ``class_name`` is empty."""
    tree = ast.parse((_ROOT / relative).read_text())
    scope: list[ast.stmt] = tree.body
    if class_name:
        owners = [
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        ]
        assert owners, f"{relative} no longer defines class {class_name}"
        scope = owners[0].body
    for node in scope:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError(f"{relative} no longer defines {class_name}.{name}()")


@pytest.mark.parametrize(("relative", "class_name", "name"), ORG_REQUEST_BODIES)
def test_an_org_request_body_copies_nothing_shared(
    relative: str, class_name: str, name: str
) -> None:
    """Neither a ``**`` unpack nor ``dict/set/frozenset/list(x.attr)``."""
    body = _method(relative, class_name, name)
    offenders: list[tuple[int, str]] = []
    for node in ast.walk(body):
        if not isinstance(node, ast.Call):
            continue
        offenders.extend(
            (keyword.lineno, ast.unparse(keyword.value))
            for keyword in node.keywords
            if keyword.arg is None and isinstance(keyword.value, ast.Attribute)
        )
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in _COPYING_CONSTRUCTORS
            and node.args
            and isinstance(node.args[0], ast.Attribute)
        ):
            offenders.append((node.lineno, ast.unparse(node)))
    assert not offenders, (
        f"{relative}:{class_name}.{name}() copies a container it reaches as an "
        f"attribute: {offenders}. The copy takes that container's lock, and on "
        f"a request path every thread serving the route takes the same one."
    )


def test_the_lists_are_not_empty() -> None:
    """A gate whose list emptied would pass forever."""
    assert DISPATCH_BODIES
    assert HYDRATORS
    assert ORG_REQUEST_BODIES
