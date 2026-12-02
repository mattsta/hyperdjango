#!/usr/bin/env python3
# hyper-test: unit
"""Validation gate: no zero-argument ``super()`` on a per-request path.

Run: uv run hyper-test no_super_on_request_paths

What was wrong
--------------
A zero-argument ``super()`` inside a method body compiles to a ``__class__``
free variable. Every call loads the closure cell holding it, and a closure cell
is one object every thread in the process shares, so on free-threaded 3.14 the
load is a contended reference count. The header map every request's headers
live in reached ``dict`` that way and measured four per cent of the machine's
control at twenty-four threads; the identical map with ``dict.get(self, ...)``
measured the control. There is no way to pin a cell.

That was one class of the defect, not one site. The modules below are the rest
of the per-request surface that had them: the exception every error response is
built from, the mapping ``request.session`` lives in, the account model's
construction hook, the public-id mixin's write, the view mixins' dispatch, a
nested route's queryset, the session mixin's write, the queryset a
single-table model compiles every one of its queries through, the soft-delete,
versioned and tenant querysets every hook of which runs per query on a mixin
model, and the timestamp mixin's write, which every model's ``save()`` runs.

What this gate proves
---------------------
Every zero-argument ``super()`` in those modules is either gone or listed in
``ALLOWED`` with a reason it is not per-request — a metaclass ``__new__``, an
``__init_subclass__``, a field constructor that runs while a class statement is
being executed. A new one anywhere else fails here, naming file and line.

``ALLOWED`` is also checked in the other direction: an entry naming a call that
no longer exists fails too, so the table cannot rot into a blanket exemption.

The SHAPE half is the runtime check: each converted method is loaded and its
code object must carry NO free variable of any kind — the ``__class__`` cell
``super()`` compiles to is one shape of it, and a constant closed over by a
class generated inside a function is another, equally shared and equally
unpinnable — and no reference to ``super``. Put one ``super()`` back, or move a
per-query constant back into a closure, and both halves name the method.

Behaviour is proved next door, by ``test_mro_base_binding.py`` (the mixins
reach exactly the implementation ``super()`` would have, including the session
model that composes two of them), ``test_named_base_behaviour.py`` (the
exception family, the session mapping and the user hook answer what they
answered before) and ``test_sti_queryset_shape.py`` (each single-table child
still compiles its own discriminator, and no two of them share a cache key).

Measured peak RSS: 160 MB.
"""

import ast
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.auth.sessions import _SessionDict
from hyperdjango.auth.user import User
from hyperdjango.exceptions import HTTPException
from hyperdjango.flash import FlashSession
from hyperdjango.mixins import SoftDeleteQuerySet, TimestampMixin, VersionedQuerySet
from hyperdjango.models import STIQuerySet
from hyperdjango.public_id import PublicIDMixin
from hyperdjango.rest import APIException, ImageUploadField, NestedViewSetMixin
from hyperdjango.signing import SignedSessionMixin
from hyperdjango.tenancy import TenantQuerySet
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import LoginRequiredMixin, PermissionRequiredMixin

_ROOT = Path(__file__).resolve().parent.parent

#: The per-request modules this gate reads. Adding one is how a module joins
#: the discipline; there is no wildcard, because a module that is NOT on a
#: request path is entitled to write ``super()`` wherever it reads best.
SCANNED: tuple[str, ...] = (
    "hyperdjango/rest.py",
    "hyperdjango/auth/sessions.py",
    "hyperdjango/auth/user.py",
    "hyperdjango/exceptions.py",
    "hyperdjango/public_id.py",
    "hyperdjango/serializers.py",
    "hyperdjango/views.py",
    "hyperdjango/request.py",
    # The session write, the ORM's metaclass and the validation base it is
    # built on. The three modules that were left out of the first sweep, each
    # because the call in it reached its base through something a concrete
    # method could not name: a mixin composed by the application, and a
    # queryset class generated while a class statement ran.
    "hyperdjango/signing.py",
    "hyperdjango/models.py",
    "hyperdjango/validation/core/model.py",
    # The queryset mixins and the timestamp mixin. A mixin cannot name its base
    # — what follows it is whatever the model composed after it — so each one
    # resolves its successor per composed class at class creation.
    "hyperdjango/mixins.py",
    "hyperdjango/tenancy.py",
    "hyperdjango/tenantref.py",
)


@dataclass(frozen=True, slots=True)
class SuperCall:
    """One zero-argument ``super()`` found in a scanned module."""

    module: str
    cls: str
    method: str
    line: int

    def where(self) -> str:
        return f"{self.module}:{self.line} {self.cls}.{self.method}"

    def key(self) -> tuple[str, str, str]:
        return (self.module, self.cls, self.method)


@dataclass(frozen=True, slots=True)
class Allowed:
    """A ``super()`` that is not on a request path, and why it is not."""

    module: str
    cls: str
    method: str
    reason: str

    def key(self) -> tuple[str, str, str]:
        return (self.module, self.cls, self.method)


#: Every remaining zero-argument ``super()`` in the scanned modules, with what
#: makes it not per-request. Class creation and module import happen once while
#: the application is being built; a closure cell read then is read once.
ALLOWED: tuple[Allowed, ...] = (
    Allowed(
        "hyperdjango/rest.py",
        "ViewSet",
        "__init_subclass__",
        "class creation: refuses unrouted authority writes once, when a viewset class statement runs",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "BaseThrottle",
        "__init_subclass__",
        "class creation: pins each throttle class once, when its class statement runs",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "ModelSerializerMeta",
        "__new__",
        "metaclass: runs once per serializer class statement, at import",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "SlugRelatedField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "DateTimeField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "ChoiceField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "MultipleChoiceField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "DecimalField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "ReadOnlyField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "HiddenField",
        "__init__",
        "serializer field: constructed in a class body, once per class",
    ),
    Allowed(
        "hyperdjango/rest.py",
        "NestedViewSetMixin",
        "__init_subclass__",
        "class creation: resolves the base get_queryset once per viewset class",
    ),
    Allowed(
        "hyperdjango/serializers.py",
        "SerializerMeta",
        "__new__",
        "metaclass: runs once per serializer class statement, at import",
    ),
    Allowed(
        "hyperdjango/public_id.py",
        "PublicIDMixin",
        "__init_subclass__",
        "class creation: validates the alphabet and resolves the base save",
    ),
    Allowed(
        "hyperdjango/public_id.py",
        "IDMixin",
        "__init_subclass__",
        "class creation: builds the model's IDManager once",
    ),
    Allowed(
        "hyperdjango/views.py",
        "View",
        "__init_subclass__",
        "class creation: resolves the method table and compiles the dispatch",
    ),
    Allowed(
        "hyperdjango/views.py",
        "LoginRequiredMixin",
        "__init_subclass__",
        "class creation: resolves the base dispatch once per view class",
    ),
    Allowed(
        "hyperdjango/views.py",
        "PermissionRequiredMixin",
        "__init_subclass__",
        "class creation: resolves the base dispatch once per view class",
    ),
    Allowed(
        "hyperdjango/signing.py",
        "SignedSessionMixin",
        "__init_subclass__",
        "class creation: builds the token engine and resolves the base save",
    ),
    Allowed(
        "hyperdjango/signing.py",
        "SignedAPIKeyMixin",
        "__init_subclass__",
        "class creation: builds the key engine once per API-key model",
    ),
    Allowed(
        "hyperdjango/models.py",
        "ModelMeta",
        "__new__",
        "metaclass: runs once per model class statement, at import",
    ),
    Allowed(
        "hyperdjango/validation/core/model.py",
        "_ModelMeta",
        "__new__",
        "metaclass: compiles the validators once per model class statement",
    ),
    Allowed(
        "hyperdjango/validation/core/model.py",
        "BaseModel",
        "__init_subclass__",
        "class creation: collects the decorated validators once per subclass",
    ),
    Allowed(
        "hyperdjango/mixins.py",
        "TimestampMixin",
        "__init_subclass__",
        "class creation: resolves the base save once per model class",
    ),
    Allowed(
        "hyperdjango/tenancy.py",
        "TenantMixin",
        "__init_subclass__",
        "class creation: fixes the model's tenant kind as a string once per class",
    ),
    Allowed(
        "hyperdjango/mixins.py",
        "SoftDeleteQuerySet",
        "__init_subclass__",
        "class creation: resolves the hooks' successors once per composed queryset",
    ),
    Allowed(
        "hyperdjango/mixins.py",
        "VersionedQuerySet",
        "__init_subclass__",
        "class creation: resolves the hooks' successors once per composed queryset",
    ),
    Allowed(
        "hyperdjango/tenancy.py",
        "TenantQuerySet",
        "__init_subclass__",
        "class creation: resolves the hooks' successors once per composed queryset",
    ),
    Allowed(
        "hyperdjango/tenancy.py",
        "TenantKindMismatch",
        "__init__",
        "refusal: built only when a query's tenant kind contradicts the context",
    ),
)

#: Methods that were converted, and must stay converted. Checked against the
#: loaded code object rather than the source, so a re-introduced ``super()``
#: fails here even if it were spelled in a way the parser missed.
CONVERTED: tuple[tuple[str, type, str], ...] = (
    ("HTTPException.__init__", HTTPException, "__init__"),
    ("APIException.__init__", APIException, "__init__"),
    ("ImageUploadField.__init__", ImageUploadField, "__init__"),
    ("NestedViewSetMixin.get_queryset", NestedViewSetMixin, "get_queryset"),
    ("User.model_post_init", User, "model_post_init"),
    ("PublicIDMixin.save", PublicIDMixin, "save"),
    ("LoginRequiredMixin.dispatch", LoginRequiredMixin, "dispatch"),
    ("PermissionRequiredMixin.dispatch", PermissionRequiredMixin, "dispatch"),
    ("FlashSession.__init__", FlashSession, "__init__"),
    ("_SessionDict.__setitem__", _SessionDict, "__setitem__"),
    ("_SessionDict.__delitem__", _SessionDict, "__delitem__"),
    ("_SessionDict.pop", _SessionDict, "pop"),
    ("_SessionDict.popitem", _SessionDict, "popitem"),
    ("_SessionDict.clear", _SessionDict, "clear"),
    ("_SessionDict.setdefault", _SessionDict, "setdefault"),
    ("_SessionDict.update", _SessionDict, "update"),
    ("SignedSessionMixin.save", SignedSessionMixin, "save"),
    ("STIQuerySet._build_where_tree", STIQuerySet, "_build_where_tree"),
    ("STIQuerySet._mixin_cache_key", STIQuerySet, "_mixin_cache_key"),
    ("STIQuerySet._collect_mixin_params", STIQuerySet, "_collect_mixin_params"),
    ("TimestampMixin.save", TimestampMixin, "save"),
    ("SoftDeleteQuerySet.__init__", SoftDeleteQuerySet, "__init__"),
    ("SoftDeleteQuerySet._clone", SoftDeleteQuerySet, "_clone"),
    ("SoftDeleteQuerySet._build_where_tree", SoftDeleteQuerySet, "_build_where_tree"),
    ("SoftDeleteQuerySet._mixin_cache_key", SoftDeleteQuerySet, "_mixin_cache_key"),
    ("VersionedQuerySet.__init__", VersionedQuerySet, "__init__"),
    ("VersionedQuerySet._clone", VersionedQuerySet, "_clone"),
    ("VersionedQuerySet._build_where_tree", VersionedQuerySet, "_build_where_tree"),
    ("VersionedQuerySet._mixin_cache_key", VersionedQuerySet, "_mixin_cache_key"),
    ("TenantQuerySet.__init__", TenantQuerySet, "__init__"),
    ("TenantQuerySet._clone", TenantQuerySet, "_clone"),
    ("TenantQuerySet._build_where_tree", TenantQuerySet, "_build_where_tree"),
    ("TenantQuerySet._mixin_cache_key", TenantQuerySet, "_mixin_cache_key"),
    (
        "TenantQuerySet._collect_mixin_params",
        TenantQuerySet,
        "_collect_mixin_params",
    ),
)


class _Finder(ast.NodeVisitor):
    """Collects every zero-argument ``super()`` call with its enclosing names."""

    def __init__(self, module: str) -> None:
        self.module = module
        self.found: list[SuperCall] = []
        self._classes: list[str] = []
        self._functions: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._classes.append(node.name)
        self.generic_visit(node)
        self._classes.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        # `super().x(...)` parses as a Call whose func is an Attribute on the
        # `super()` Call, so the inner call is what this visit reaches; a bare
        # `super()` bound to a local reaches it the same way.
        if isinstance(func, ast.Name) and func.id == "super" and not node.args:
            self.found.append(
                SuperCall(
                    module=self.module,
                    cls=self._classes[-1] if self._classes else "<module>",
                    method=self._functions[-1] if self._functions else "<class body>",
                    line=node.lineno,
                )
            )
        self.generic_visit(node)


def _scan(module: str) -> list[SuperCall]:
    source = (_ROOT / module).read_text(encoding="utf-8")
    finder = _Finder(module)
    finder.visit(ast.parse(source))
    return finder.found


def test_every_super_is_accounted_for() -> None:
    allowed = {entry.key() for entry in ALLOWED}
    seen: set[tuple[str, str, str]] = set()
    for module in SCANNED:
        for call in _scan(module):
            seen.add(call.key())
            check(
                f"{call.where()} is not a per-request super()",
                call.key() in allowed,
                "a zero-argument super() loads a shared __class__ cell on every "
                "call — name the base, or add it to ALLOWED with the reason it "
                "does not run per request",
            )
    for entry in ALLOWED:
        check(
            f"ALLOWED entry {entry.module} {entry.cls}.{entry.method} is real",
            entry.key() in seen,
            "the call it exempts no longer exists — delete the entry",
        )
        check(
            f"ALLOWED entry {entry.cls}.{entry.method} gives a reason",
            bool(entry.reason.strip()),
        )


def test_converted_methods_carry_no_class_cell() -> None:
    for label, owner, method in CONVERTED:
        code = owner.__dict__[method].__code__
        check(
            f"{label} carries no __class__ cell",
            "__class__" not in code.co_freevars,
            f"freevars={code.co_freevars}",
        )
        check(
            f"{label} does not reference super",
            "super" not in code.co_names,
            f"co_names={code.co_names}",
        )
        check(
            f"{label} carries no free variables at all",
            code.co_freevars == (),
            f"freevars={code.co_freevars} — ANY free variable read per call is "
            f"a load of one cell every thread in the process shares, which is "
            f"the same shape as the __class__ cell and equally unpinnable",
        )


def main() -> bool:
    test_every_super_is_accounted_for()
    test_converted_methods_carry_no_class_cell()
    return finish()


if __name__ == "__main__":
    run_main(main)
