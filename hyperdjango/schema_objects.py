"""SQL functions and views, declared on the model that owns them.

Some of a schema is not a table. A job queue claims its next job in a
PL/pgSQL function, because only the database can enforce a queue's caps for
every claimer, and it reports DAG progress through views. These used to be
DDL strings in an application's own SQL files and installer, which ``hyper
setup`` never saw. Now a model declares them::

    class Job(TimestampMixin):
        class Meta:
            table = "jobs"
            functions = (
                SqlFunction(
                    name="claim_job",
                    args=(FunctionArg("p_queue", "text"),),
                    returns="jobs",
                    setof=True,
                    body=CLAIM_BODY,
                    settings=frozendict({"lock_timeout": "50ms"}),
                    comment="Atomically admit at most one queued job.",
                ),
            )
            views = (SqlView(name="job_counts", query="SELECT queue, count(*) ..."),)

``hyper setup`` creates them after every table exists, functions before views
(a view may call one). Each statement reads the catalog first and creates,
replaces or drops only what is not as declared, so a re-run against a live
schema issues no DDL for an object that is already right.

A function's identity is its name: a declaration with another signature
replaces the old one (dropped by name, so a past signature does not linger as
an overload). Its ``search_path`` is pinned to ``pg_catalog``, the schema it
is created in, then ``pg_temp``, the same as the framework's row triggers, so
no schema earlier on a caller's path can shadow a table or builtin it names.
A view is compared by PostgreSQL's own deparse of the declared query: a
probe of it is created as a temporary view, so formatting differences are no
difference and a changed query is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from hyperdjango.constraints import render_sql_literal
from hyperdjango.immortal import immortal
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.table_comments import validate_comment

#: Dollar-quote tags of the guarded blocks.
_FUNCTION_TAG = "$hyper_function_ddl$"
_VIEW_TAG = "$hyper_view_ddl$"
_TRIGGER_TAG = "$hyper_app_trigger_ddl$"
RESERVED_TAGS = (_FUNCTION_TAG, _VIEW_TAG, _TRIGGER_TAG)

#: The events a trigger may fire on.
_EVENTS = frozenset({"insert", "update", "delete", "truncate"})

#: A type as a function argument or result may name it: a (possibly
#: schema-free, possibly array or multi-word) type name. Checked so a
#: declaration cannot smuggle a clause into the CREATE statement.
_TYPE = immortal(re.compile(r"[a-z_][a-z0-9_ ]*(?:\([0-9, ]+\))?(?:\[\])*\Z"))

#: ``provolatile`` for each volatility.
_VOLATILITY_CODE: frozendict[str, str] = frozendict(
    {"volatile": "v", "stable": "s", "immutable": "i"}
)

#: A setting name a function may carry in ``SET``.
_SETTING = immortal(re.compile(r"[a-z_][a-z0-9_.]*\Z"))


def _ident(name: str, what: str, *, kind: str) -> str:
    """A lowercase SQL identifier (the names these objects may have: they are
    compared with the catalog), by the platform's one identifier rule."""
    return validate_identifier(name, kind=kind, source=what, lowercase=True)


def _type(spelling: str, what: str) -> str:
    if not isinstance(spelling, str) or not _TYPE.match(spelling):
        raise ValueError(f"{what} {spelling!r} is not a type name")
    return spelling


def _no_tags(text: str, what: str) -> None:
    for tag in RESERVED_TAGS:
        if tag in text:
            raise ValueError(f"{what} may not contain {tag!r}")


@dataclass(frozen=True, slots=True)
class FunctionArg:
    """One input argument: its name and its type."""

    name: str
    type: str

    def __post_init__(self) -> None:
        _ident(self.name, "FunctionArg name", kind="argument")
        _type(self.type, "FunctionArg type")


@dataclass(frozen=True, slots=True)
class SqlFunction:
    """A function ``hyper setup`` creates in the model's schema."""

    name: str
    args: tuple[FunctionArg, ...]
    returns: str
    body: str
    setof: bool = False
    language: Literal["plpgsql", "sql"] = "plpgsql"
    volatility: Literal["volatile", "stable", "immutable"] = "volatile"
    settings: frozendict[str, str] = field(default_factory=frozendict)
    security_definer: bool = False
    comment: str | None = None

    def __post_init__(self) -> None:
        _ident(self.name, "SqlFunction name", kind="function")
        _type(self.returns, f"SqlFunction {self.name} returns")
        if self.language not in ("plpgsql", "sql"):
            raise ValueError(f"SqlFunction {self.name}: language {self.language!r}")
        if self.volatility not in _VOLATILITY_CODE:
            raise ValueError(f"SqlFunction {self.name}: volatility {self.volatility!r}")
        if len({arg.name for arg in self.args}) != len(self.args):
            raise ValueError(f"SqlFunction {self.name}: two arguments share a name")
        for name in self.settings:
            if not _SETTING.match(name) or name == "search_path":
                raise ValueError(
                    f"SqlFunction {self.name}: setting {name!r} (search_path is "
                    f"pinned by the platform)"
                )
        if not self.body.strip():
            raise ValueError(f"SqlFunction {self.name} has an empty body")
        _no_tags(self.body, f"SqlFunction {self.name} body")
        if self.comment is not None:
            validate_comment(self.comment, f"SqlFunction {self.name} comment")

    def identity(self) -> str:
        """``name(type, ...)``: what ``to_regprocedure`` and COMMENT take."""
        return f"{self.name}({', '.join(arg.type for arg in self.args)})"

    def _argument_list(self) -> str:
        return ", ".join(f"{qi(arg.name)} {arg.type}" for arg in self.args)

    def _config_array(self) -> str:
        """The ``proconfig`` the function holds once created: its settings in
        declaration order, then the pinned search path."""
        entries = [
            render_sql_literal(f"{name}={value}")
            for name, value in self.settings.items()
        ]
        entries.append("hyper_path")
        return f"ARRAY[{', '.join(entries)}]::text[]"

    def create_sql(self) -> str:
        """Create or bring the function to this declaration; a no-op when it
        already is. One statement."""
        name_lit = render_sql_literal(self.name)
        identity_lit = render_sql_literal(self.identity())
        body_lit = render_sql_literal(self.body)
        returns = f"SETOF {self.returns}" if self.setof else self.returns
        arg_names = (
            "ARRAY["
            + ", ".join(render_sql_literal(arg.name) for arg in self.args)
            + "]::text[]"
            if self.args
            else "NULL::text[]"
        )
        settings = "".join(
            f" SET {name} = {render_sql_literal(value)}"
            for name, value in self.settings.items()
        )
        security = " SECURITY DEFINER" if self.security_definer else ""
        # format() reads every % in its template: the declaration's own text
        # is escaped, and only the two placeholders after it are format's.
        declared = (
            f"CREATE OR REPLACE FUNCTION {qi(self.name)}({self._argument_list()}) "
            f"RETURNS {returns} LANGUAGE {self.language} {self.volatility.upper()}"
            f"{security}{settings}"
        ).replace("%", "%%")
        create = f"{declared} SET search_path = pg_catalog, %s, pg_temp AS %L"
        lines = [
            f"DO {_FUNCTION_TAG}",
            "DECLARE",
            "    hyper_oid oid := to_regprocedure(quote_ident(current_schema()) "
            f"|| '.' || {identity_lit});",
            "    hyper_path text := 'search_path=pg_catalog, ' || "
            "quote_ident(current_schema()) || ', pg_temp';",
            "    hyper_stale text;",
            "BEGIN",
            # Every other function of this name is a past signature of it.
            "    FOR hyper_stale IN SELECT p.oid::regprocedure::text FROM pg_proc p",
            "        WHERE p.pronamespace = current_schema()::regnamespace",
            f"          AND p.proname = {name_lit} AND p.oid IS DISTINCT FROM hyper_oid",
            "    LOOP",
            "        EXECUTE 'DROP FUNCTION ' || hyper_stale;",
            "    END LOOP;",
            # A changed result or argument name is not something CREATE OR
            # REPLACE may change: the old one is dropped first.
            "    IF hyper_oid IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_proc p",
            "        WHERE p.oid = hyper_oid",
            f"          AND p.proretset = {'TRUE' if self.setof else 'FALSE'}",
            f"          AND p.prorettype = to_regtype({render_sql_literal(self.returns)})",
            f"          AND p.proargnames IS NOT DISTINCT FROM {arg_names}) THEN",
            "        EXECUTE 'DROP FUNCTION ' || hyper_oid::regprocedure::text;",
            "        hyper_oid := NULL;",
            "    END IF;",
            "    IF hyper_oid IS NULL OR NOT EXISTS (SELECT 1 FROM pg_proc p",
            "        JOIN pg_language l ON l.oid = p.prolang",
            "        WHERE p.oid = hyper_oid",
            f"          AND p.prosrc = {body_lit}",
            f"          AND l.lanname = {render_sql_literal(self.language)}",
            f"          AND p.provolatile = {render_sql_literal(_VOLATILITY_CODE[self.volatility])}",
            f"          AND p.prosecdef = {'TRUE' if self.security_definer else 'FALSE'}",
            f"          AND p.proconfig IS NOT DISTINCT FROM {self._config_array()}) THEN",
            f"        EXECUTE format({render_sql_literal(create)}, "
            f"quote_ident(current_schema()), {body_lit});",
            "    END IF;",
        ]
        if self.comment is not None:
            comment_lit = render_sql_literal(self.comment)
            lines += [
                "    hyper_oid := to_regprocedure(quote_ident(current_schema()) "
                f"|| '.' || {identity_lit});",
                "    IF obj_description(hyper_oid, 'pg_proc') IS DISTINCT FROM "
                f"{comment_lit} THEN",
                f"        COMMENT ON FUNCTION {qi(self.name)}"
                f"({', '.join(arg.type for arg in self.args)}) IS {comment_lit};",
                "    END IF;",
            ]
        lines += ["END", _FUNCTION_TAG]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class SqlView:
    """A view ``hyper setup`` creates after every table."""

    name: str
    query: str
    comment: str | None = None

    def __post_init__(self) -> None:
        _ident(self.name, "SqlView name", kind="view")
        if not self.query.strip():
            raise ValueError(f"SqlView {self.name} has an empty query")
        if ";" in self.query:
            raise ValueError(f"SqlView {self.name}: the query is one statement")
        _no_tags(self.query, f"SqlView {self.name} query")
        if self.comment is not None:
            validate_comment(self.comment, f"SqlView {self.name} comment")

    def create_sql(self) -> str:
        """Create or bring the view to this declaration; a no-op when
        PostgreSQL deparses the live view and the declared query the same.
        One statement."""
        name_lit = render_sql_literal(self.name)
        probe = "hyper_view_probe"
        lines = [
            f"DO {_VIEW_TAG}",
            "BEGIN",
            f"    IF to_regclass({name_lit}) IS NULL THEN",
            f"        CREATE VIEW {qi(self.name)} AS {self.query};",
            "    ELSE",
            # A probe an interrupted run left in this session is not this one.
            f"        DROP VIEW IF EXISTS pg_temp.{probe};",
            f"        CREATE TEMP VIEW {probe} AS {self.query};",
            f"        IF pg_get_viewdef('pg_temp.{probe}'::regclass) IS DISTINCT FROM "
            f"pg_get_viewdef(to_regclass({name_lit})) THEN",
            f"            DROP VIEW pg_temp.{probe};",
            "            BEGIN",
            f"                CREATE OR REPLACE VIEW {qi(self.name)} AS {self.query};",
            # A view whose columns changed shape cannot be replaced in place.
            "            EXCEPTION WHEN invalid_table_definition OR "
            "datatype_mismatch OR feature_not_supported THEN",
            f"                DROP VIEW {qi(self.name)};",
            f"                CREATE VIEW {qi(self.name)} AS {self.query};",
            "            END;",
            "        ELSE",
            f"            DROP VIEW pg_temp.{probe};",
            "        END IF;",
            "    END IF;",
        ]
        if self.comment is not None:
            comment_lit = render_sql_literal(self.comment)
            lines += [
                f"    IF obj_description(to_regclass({name_lit}), 'pg_class') "
                f"IS DISTINCT FROM {comment_lit} THEN",
                f"        COMMENT ON VIEW {qi(self.name)} IS {comment_lit};",
                "    END IF;",
            ]
        lines += ["END", _VIEW_TAG]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class SqlTrigger:
    """A trigger on the declaring model's table, running a function.

    ``deferrable`` makes it a constraint trigger (``"deferred"``: INITIALLY
    DEFERRED, fired at COMMIT; ``"immediate"``: INITIALLY IMMEDIATE), which
    PostgreSQL allows only AFTER and FOR EACH ROW. ``arguments`` are the
    literal strings the function reads as ``TG_ARGV``. ``when`` is the
    trigger's WHEN condition, ``update_of`` the columns an UPDATE must name.
    """

    name: str
    timing: Literal["before", "after"]
    events: tuple[Literal["insert", "update", "delete", "truncate"], ...]
    function: str
    arguments: tuple[str, ...] = ()
    update_of: tuple[str, ...] = ()
    when: str | None = None
    for_each: Literal["row", "statement"] = "row"
    deferrable: Literal["deferred", "immediate"] | None = None
    comment: str | None = None

    def __post_init__(self) -> None:
        _ident(self.name, "SqlTrigger name", kind="trigger")
        _ident(self.function, f"SqlTrigger {self.name} function", kind="function")
        if self.name.startswith("hyper_"):
            raise ValueError(
                f"SqlTrigger {self.name}: names starting hyper_ are the "
                f"framework's own triggers"
            )
        if self.timing not in ("before", "after"):
            raise ValueError(f"SqlTrigger {self.name}: timing {self.timing!r}")
        if not self.events or not set(self.events) <= _EVENTS:
            raise ValueError(f"SqlTrigger {self.name}: events {self.events!r}")
        if len(set(self.events)) != len(self.events):
            raise ValueError(f"SqlTrigger {self.name}: an event named twice")
        if self.for_each not in ("row", "statement"):
            raise ValueError(f"SqlTrigger {self.name}: for_each {self.for_each!r}")
        if self.update_of and "update" not in self.events:
            raise ValueError(f"SqlTrigger {self.name}: update_of needs an update event")
        for column in self.update_of:
            _ident(column, f"SqlTrigger {self.name} update_of column", kind="column")
        if "truncate" in self.events and self.for_each != "statement":
            raise ValueError(f"SqlTrigger {self.name}: truncate fires per statement")
        if self.deferrable is not None and (
            self.deferrable not in ("deferred", "immediate")
            or self.timing != "after"
            or self.for_each != "row"
        ):
            raise ValueError(
                f"SqlTrigger {self.name}: a deferrable (constraint) trigger is "
                f"AFTER ... FOR EACH ROW, deferred or immediate"
            )
        for argument in self.arguments:
            if not isinstance(argument, str):
                raise ValueError(f"SqlTrigger {self.name}: arguments are strings")
            _no_tags(argument, f"SqlTrigger {self.name} argument")
        if self.when is not None:
            if not self.when.strip() or ";" in self.when:
                raise ValueError(f"SqlTrigger {self.name}: when is one expression")
            _no_tags(self.when, f"SqlTrigger {self.name} when")
        if self.comment is not None:
            validate_comment(self.comment, f"SqlTrigger {self.name} comment")

    def _definition(self, table_sql: str) -> str:
        """The CREATE [CONSTRAINT] TRIGGER statement on ``table_sql``."""
        kind = "CONSTRAINT TRIGGER" if self.deferrable is not None else "TRIGGER"
        events: list[str] = []
        for event in self.events:
            if event == "update" and self.update_of:
                events.append("UPDATE OF " + ", ".join(qi(c) for c in self.update_of))
            else:
                events.append(event.upper())
        deferral = (
            f" DEFERRABLE INITIALLY {self.deferrable.upper()}"
            if self.deferrable is not None
            else ""
        )
        when = f" WHEN ({self.when})" if self.when is not None else ""
        arguments = ", ".join(render_sql_literal(a) for a in self.arguments)
        return (
            f"CREATE {kind} {qi(self.name)} {self.timing.upper()} "
            f"{' OR '.join(events)} ON {table_sql}{deferral} "
            f"FOR EACH {self.for_each.upper()}{when} "
            f"EXECUTE FUNCTION {qi(self.function)}({arguments})"
        )

    def create_sql(self, table: str) -> str:
        """Create or bring the trigger on ``table`` to this declaration; a
        no-op when PostgreSQL deparses the live trigger as it deparses this
        declaration. One statement.

        The comparison is PostgreSQL's own: the declaration is created on a
        temporary copy of the table's columns (``LIKE``), and the two
        ``pg_get_triggerdef`` texts compared with their ON clause set aside.
        Only a trigger that differs is dropped and created again, which is
        the one path that locks the table.
        """
        table_lit = render_sql_literal(qi(table))
        name_lit = render_sql_literal(self.name)
        probe = "pg_temp.hyper_trigger_probe"
        lines = [
            f"DO {_TRIGGER_TAG}",
            "DECLARE",
            "    hyper_live text;",
            "    hyper_probe text;",
            "BEGIN",
            "    SELECT pg_get_triggerdef(t.oid) INTO hyper_live FROM pg_trigger t "
            f"WHERE t.tgrelid = to_regclass({table_lit})",
            f"       AND t.tgname = {name_lit} AND NOT t.tgisinternal;",
            "    IF hyper_live IS NOT NULL THEN",
            f"        DROP TABLE IF EXISTS {probe};",
            f"        CREATE TEMP TABLE hyper_trigger_probe (LIKE {qi(table)});",
            f"        {self._definition(probe)};",
            # pg_get_triggerdef always qualifies the relation (pg_temp.probe,
            # schema.table): the ON clause is the one place the two differ.
            "        SELECT regexp_replace(pg_get_triggerdef(t.oid), ' ON [^ ]+ ', ' ON _ ')",
            "          INTO hyper_probe FROM pg_trigger t "
            f"WHERE t.tgrelid = '{probe}'::regclass",
            f"           AND t.tgname = {name_lit};",
            f"        DROP TABLE {probe};",
            "        IF hyper_probe IS DISTINCT FROM "
            "regexp_replace(hyper_live, ' ON [^ ]+ ', ' ON _ ') THEN",
            f"            DROP TRIGGER {qi(self.name)} ON {qi(table)};",
            "            hyper_live := NULL;",
            "        END IF;",
            "    END IF;",
            "    IF hyper_live IS NULL THEN",
            f"        {self._definition(qi(table))};",
            "    END IF;",
        ]
        if self.comment is not None:
            comment_lit = render_sql_literal(self.comment)
            lines += [
                "    IF (SELECT obj_description(t.oid, 'pg_trigger') FROM pg_trigger t "
                f"WHERE t.tgrelid = to_regclass({table_lit})",
                f"          AND t.tgname = {name_lit})",
                f"       IS DISTINCT FROM {comment_lit} THEN",
                f"        COMMENT ON TRIGGER {qi(self.name)} ON {qi(table)} IS {comment_lit};",
                "    END IF;",
            ]
        lines += ["END", _TRIGGER_TAG]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class BoundTrigger:
    """A declared trigger and the table it is on."""

    table: str
    trigger: SqlTrigger

    def create_sql(self) -> str:
        return self.trigger.create_sql(self.table)


@dataclass(frozen=True, slots=True)
class SchemaObjects:
    """Every function, trigger and view a set of models declares, in
    creation order: functions, then the triggers that run them, then views.

    ``trigger_tables`` names each table whose model declares
    ``Meta.triggers``: such a model owns the table's application triggers,
    and one it no longer declares is dropped. A table whose model declares
    none keeps whatever triggers it has.
    """

    functions: tuple[SqlFunction, ...] = ()
    triggers: tuple[BoundTrigger, ...] = ()
    views: tuple[SqlView, ...] = ()
    trigger_tables: tuple[str, ...] = ()

    def statements(self) -> tuple[str, ...]:
        return (
            *(function.create_sql() for function in self.functions),
            *(bound.create_sql() for bound in self.triggers),
            *(view.create_sql() for view in self.views),
        )

    def declared_triggers(self, table: str) -> frozenset[str]:
        return frozenset(b.trigger.name for b in self.triggers if b.table == table)


def validate_functions(
    declared: tuple[SqlFunction, ...], where: str
) -> tuple[SqlFunction, ...]:
    """``Meta.functions`` as declared: a tuple of :class:`SqlFunction`.
    Checked at runtime too: a ``Meta`` attribute holds whatever was written."""
    if not isinstance(declared, (tuple, list)) or not all(
        isinstance(item, SqlFunction) for item in declared
    ):
        raise TypeError(f"{where} is a tuple of SqlFunction(...), got {declared!r}")
    return tuple(declared)


def validate_triggers(
    declared: tuple[SqlTrigger, ...], where: str
) -> tuple[SqlTrigger, ...]:
    """``Meta.triggers`` as declared: a tuple of :class:`SqlTrigger`, names
    distinct. Checked at runtime too."""
    if not isinstance(declared, (tuple, list)) or not all(
        isinstance(item, SqlTrigger) for item in declared
    ):
        raise TypeError(f"{where} is a tuple of SqlTrigger(...), got {declared!r}")
    names = [item.name for item in declared]
    if len(set(names)) != len(names):
        raise ValueError(f"{where} names one trigger twice: {names}")
    return tuple(declared)


def validate_views(declared: tuple[SqlView, ...], where: str) -> tuple[SqlView, ...]:
    """``Meta.views`` as declared: a tuple of :class:`SqlView`. Checked at
    runtime too."""
    if not isinstance(declared, (tuple, list)) or not all(
        isinstance(item, SqlView) for item in declared
    ):
        raise TypeError(f"{where} is a tuple of SqlView(...), got {declared!r}")
    return tuple(declared)


__all__ = [
    "BoundTrigger",
    "FunctionArg",
    "SchemaObjects",
    "SqlFunction",
    "SqlTrigger",
    "SqlView",
    "validate_functions",
    "validate_triggers",
    "validate_views",
]
