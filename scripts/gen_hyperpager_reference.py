"""Render HyperPager's reference tables from the code that defines them.

Three tables in the HyperPager docs restate facts the code owns, and each
drifted while it was hand-kept: the scope table named 2 of the ``pager.*``
scopes, the metrics table 7 of the series (with a wrong label), and the
routing-rule language had one example and no reference. Each is now
rendered from its source and delimited by HTML comment markers:

* ``scopes`` (``services/hyperpager/README.md``) -- every ``pager.*`` scope
  an organization API key may hold and the operations it opens, read from
  the application's OpenAPI document (the guard on each route is what it
  is built from);
* ``metrics`` (``services/hyperpager/README.md``) -- every series HyperPager
  registers: name, type, labels and its help text, read from the
  registration calls themselves;
* ``config`` (``services/hyperpager/README.md``) -- every key of the
  service's configuration (``site.toml`` / ``HYPERPAGER_*``) with its default
  and the field's own docstring, and the platform settings HyperPager
  registers (``PAGER_*``, ``HYPER_PAGER_*`` in the environment);
* ``rules`` (``docs/hyperpager-rules.md``) -- the routing-rule language: the
  fields each stage may read, the decisions each may make, the actions,
  scopes and the grammar, read from ``rules/catalog.py`` and
  ``rules/rules.lark``.

``tests/test_hyperpager_reference_is_generated.py`` holds every region to
what this renders now.

Usage:
    uv run python scripts/gen_hyperpager_reference.py            # print all
    uv run python scripts/gen_hyperpager_reference.py --write    # rewrite the docs
    uv run python scripts/gen_hyperpager_reference.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
# The models import signs nothing here, but a signed-key model asks for its
# signing keys at class creation: a DEBUG process derives per-process keys
# instead of refusing for want of a deployment secret. Nothing this script
# renders depends on a key.
# env-boundary: a docs generator choosing its own process mode before import.
os.environ.setdefault("HYPER_DEBUG", "1")

from hyperdjango.conf import SETTING_DEFINITIONS  # noqa: E402
from hyperdjango.openapi import generate_openapi  # noqa: E402
from hyperdjango.site_config import SiteConfig, secret_spec  # noqa: E402
from services.hyperpager import (  # noqa: E402, F401 -- register PAGER_* settings
    chat,
    runbooks,
    ticketing,
)
from services.hyperpager.config import HyperPagerSiteConfig  # noqa: E402
from services.hyperpager.rules.catalog import (  # noqa: E402
    ACTIONS,
    FAMILIES,
    FIELDS,
    ROUTE_KINDS,
    SCOPE_ORDER,
    SCOPE_STAGES,
    SETTABLE,
    FieldSpec,
    SetSpec,
    ValueKind,
)
from services.hyperpager.rules.model import Stage  # noqa: E402
lazy from services.hyperpager.app import app as pager_app

SERVICE_DIR = REPO_ROOT / "services" / "hyperpager"
README = SERVICE_DIR / "README.md"
RULES_DOC = REPO_ROOT / "docs" / "hyperpager-rules.md"
GRAMMAR = SERVICE_DIR / "rules" / "rules.lark"
CONFIG_SOURCE = SERVICE_DIR / "config.py"
SITE_CONFIG_SOURCE = REPO_ROOT / "hyperdjango" / "site_config.py"
CONFIG_ENV_PREFIX = "HYPERPAGER_"
#: The platform settings HyperPager registers (its outbound targets'
#: development openings).
PAGER_SETTING_PREFIX = "PAGER_"

SCOPE_PREFIX = "pager."
METRIC_PREFIX = "hyperdjango_pager_"
_METRIC_KINDS = frozendict(
    {
        "Counter": "counter",
        "CounterVec": "counter",
        "Gauge": "gauge",
        "GaugeVec": "gauge",
        "Histogram": "histogram",
        "HistogramVec": "histogram",
    }
)
#: The words an action's class is written as, in rule text.
_ACTION_WORDS = frozendict(
    {
        "Suppress": "`suppress`",
        "SetField": "`set <name> <value>`",
        "Route": '`route <kind> "<name>"`',
        "Label": "`label <key> = <value>`",
        "PageVia": "`page via <channel> [after <duration>]`",
        "Quiet": "`quiet hold|deliver|skip|escalate_through`",
        "LevelBehaviour": "`level wait|proceed`",
    }
)


@dataclass(frozen=True, slots=True)
class Region:
    """One generated region: the file it lives in, its marker name and the
    function that renders its body."""

    path: Path
    name: str
    render: Callable[[], str]

    @property
    def begin(self) -> str:
        return f"<!-- BEGIN generated {self.name} -->"

    @property
    def end(self) -> str:
        return f"<!-- END generated {self.name} -->"

    def block(self) -> str:
        return (
            f"{self.begin}\n<!-- regenerate: uv run python "
            f"scripts/gen_hyperpager_reference.py --write -->\n\n"
            f"{self.render().rstrip()}\n\n{self.end}"
        )


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("``", "`").replace("|", "\\|")


# ── scopes ──────────────────────────────────────────────────────────────────


def render_scopes() -> str:
    """Every ``pager.*`` scope and the operations an organization API key
    holding it may call, from the application's OpenAPI document."""
    spec = generate_openapi(pager_app)
    by_scope: dict[str, list[str]] = {}
    paths = spec["paths"]
    assert isinstance(paths, dict)
    for path, operations in paths.items():
        assert isinstance(operations, dict)
        for method, operation in operations.items():
            assert isinstance(operation, dict)
            for requirement in operation.get("security") or ():
                assert isinstance(requirement, dict)
                for scope in requirement.get("apiKeyAuth") or ():
                    if str(scope).startswith(SCOPE_PREFIX):
                        by_scope.setdefault(str(scope), []).append(
                            f"`{method.upper()} {path}`"
                        )
    lines = [
        "| Scope | Operations a key holding it may call |",
        "| ----- | ------------------------------------ |",
    ]
    for scope in sorted(by_scope):
        lines.append(f"| `{scope}` | {', '.join(sorted(set(by_scope[scope])))} |")
    return "\n".join(lines)


# ── metrics ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    kind: str
    labels: tuple[str, ...]
    help: str


def _string(node: ast.expr) -> str | None:
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        else None
    )


def metrics_of(source: str) -> list[Metric]:
    """Each metric ``source`` registers (``_tel_metrics.Counter("name",
    "help", label_names=(...))``)."""
    found: list[Metric] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        callee = node.func
        kind = (
            callee.attr
            if isinstance(callee, ast.Attribute)
            else (callee.id if isinstance(callee, ast.Name) else "")
        )
        name = _string(node.args[0])
        text = _string(node.args[1])
        if kind not in _METRIC_KINDS or name is None or text is None:
            continue
        labels: tuple[str, ...] = ()
        if len(node.args) > 2 and isinstance(node.args[2], ast.Tuple):
            labels = tuple(
                s for s in (_string(e) for e in node.args[2].elts) if s is not None
            )
        for keyword in node.keywords:
            if keyword.arg == "label_names" and isinstance(keyword.value, ast.Tuple):
                labels = tuple(
                    s for s in (_string(e) for e in keyword.value.elts) if s is not None
                )
        found.append(Metric(name, _METRIC_KINDS[kind], labels, text))
    return found


def render_metrics() -> str:
    """Every series HyperPager registers."""
    metrics: list[Metric] = []
    for path in sorted(SERVICE_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        metrics.extend(
            m
            for m in metrics_of(path.read_text(encoding="utf-8"))
            if m.name.startswith(METRIC_PREFIX)
        )
    lines = [
        "| Series | Type | Labels | What |",
        "| ------ | ---- | ------ | ---- |",
    ]
    for m in sorted(metrics, key=lambda m: m.name):
        labels = ", ".join(f"`{label}`" for label in m.labels) or "—"
        lines.append(f"| `{m.name}` | {m.kind} | {labels} | {_cell(m.help)} |")
    return "\n".join(lines)


# ── configuration ───────────────────────────────────────────────────────────


def _class_docs(source: Path, class_name: str) -> dict[str, str]:
    """Each field docstring of ``class_name`` in ``source`` (a string
    statement right after the field)."""
    docs: dict[str, str] = {}
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            body = node.body
            for here, after in zip(body, body[1:], strict=False):
                if (
                    isinstance(here, ast.AnnAssign)
                    and isinstance(here.target, ast.Name)
                    and isinstance(after, ast.Expr)
                ):
                    text = _string(after.value)
                    if text is not None:
                        docs[here.target.id] = text
    return docs


def _config_docs() -> dict[str, str]:
    """Each configuration field's docstring: the platform's ``SiteConfig``
    fields, then HyperPager's own (which win where it redeclares one)."""
    return {
        **_class_docs(SITE_CONFIG_SOURCE, SiteConfig.__name__),
        **_class_docs(CONFIG_SOURCE, HyperPagerSiteConfig.__name__),
    }


def _default_of(name: str, defaults: dict[str, object]) -> str:
    if name == "theme":
        return "`[theme]` table"
    value = defaults[name]
    if isinstance(value, str):
        return f'`"{value}"`'
    return f"`{value!r}`"


def render_config() -> str:
    """The service's configuration keys, then the platform settings it
    registers."""
    docs = _config_docs()
    defaults = dataclasses.asdict(HyperPagerSiteConfig())
    lines = [
        "| `site.toml` key | Environment | Default | What |",
        "| --------------- | ----------- | ------- | ---- |",
    ]
    for field in dataclasses.fields(HyperPagerSiteConfig):
        if field.name.startswith("_"):
            continue  # internal state, not configuration
        doc = docs.get(field.name, "")
        spec = secret_spec(field)
        if spec is not None:
            required = " — required with DEBUG off" if spec.required else ""
            doc = f"**Secret**{required}; never printed. {doc}"
        env = (
            f"`{CONFIG_ENV_PREFIX}THEME_<COLOUR>`"
            if field.name == "theme"
            else f"`{CONFIG_ENV_PREFIX}{field.name.upper()}`"
        )
        lines.append(
            f"| `{field.name}` | {env} | {_default_of(field.name, defaults)} | {_cell(doc) or '—'} |"
        )
    lines += [
        "",
        "The platform settings HyperPager registers (a deployment sets them like",
        "any setting: `HYPER_<NAME>` in the environment, Django settings, `.env`):",
        "",
        "| Setting | Environment | Default | What |",
        "| ------- | ----------- | ------- | ---- |",
    ]
    for name in sorted(
        n for n in SETTING_DEFINITIONS if n.startswith(PAGER_SETTING_PREFIX)
    ):
        defn = SETTING_DEFINITIONS[name]
        lines.append(
            f"| `{name}` | `HYPER_{name}` | `{defn.default!r}` | {_cell(defn.description)} |"
        )
    return "\n".join(lines)


# ── routing rules ───────────────────────────────────────────────────────────


def _field_type(spec: FieldSpec) -> str:
    if spec.values:
        return f"{spec.type.value}: " + ", ".join(f"`{v}`" for v in sorted(spec.values))
    return spec.type.value


def _set_value(spec: SetSpec) -> str:
    match spec.kind:
        case ValueKind.ENUM:
            return ", ".join(f"`{v}`" for v in sorted(spec.values))
        case ValueKind.INTEGER:
            return f"an integer, {spec.low} to {spec.high}"
        case ValueKind.DURATION:
            return f"a duration (`30s`, `5m`, `2h`, `1d`), at most {spec.high} s"


def render_rules() -> str:
    """The routing-rule language's reference: fields, decisions, actions,
    scopes and the grammar."""
    out: list[str] = []
    for stage in Stage:
        out.append(f"### `on {stage.value}:`\n")
        out.append("| Field | Type | Meaning |")
        out.append("| ----- | ---- | ------- |")
        for name, spec in sorted(FIELDS[stage].items()):
            out.append(f"| `{name}` | {_field_type(spec)} | {_cell(spec.doc) or '—'} |")
        for prefix, family in sorted(FAMILIES[stage].items()):
            if family.max_parts > 1:
                shown = f"`{prefix}.<path>` (1 to {family.max_parts} parts)"
            else:
                shown = f"`{prefix}.<key>`"
            out.append(
                f"| {shown} | {_field_type(family.spec)} | "
                f"{_cell(family.spec.doc) or '—'} |"
            )
        actions = sorted(_ACTION_WORDS[a.__name__] for a in ACTIONS[stage])
        out.append("")
        out.append(f"Actions: {', '.join(actions)}.")
        if SETTABLE[stage]:
            out.append("")
            out.append("| `set` | Value | Meaning |")
            out.append("| ----- | ----- | ------- |")
            for name, spec in sorted(SETTABLE[stage].items()):
                out.append(
                    f"| `{name}` | {_set_value(spec)} | {_cell(spec.doc) or '—'} |"
                )
        if ROUTE_KINDS[stage]:
            kinds = ", ".join(
                f'`route {k.value} "…"`'
                for k in sorted(ROUTE_KINDS[stage], key=lambda k: k.value)
            )
            out.append("")
            out.append(f"Routes: {kinds}.")
        out.append("")
    out.append("### Scopes\n")
    out.append(
        "Widest first; a narrower scope's decision overrides a wider one's unless the wider rule is `locked`.\n"
    )
    out.append("| Scope | Stages it may hold rules for |")
    out.append("| ----- | ---------------------------- |")
    for scope in SCOPE_ORDER:
        stages = ", ".join(f"`{s.value}`" for s in Stage if s in SCOPE_STAGES[scope])
        out.append(f"| `{scope.value}` | {stages} |")
    out.append("")
    out.append("### Grammar\n")
    out.append(
        "`services/hyperpager/rules/rules.lark`, parsed LALR(1) by Lark with its "
        "contextual lexer:\n"
    )
    grammar = "\n".join(
        line
        for line in GRAMMAR.read_text(encoding="utf-8").splitlines()
        if not line.startswith("//")
    ).strip()
    out.append(f"```\n{grammar}\n```")
    return "\n".join(out)


REGIONS: tuple[Region, ...] = (
    Region(README, "pager scopes", render_scopes),
    Region(README, "pager metrics", render_metrics),
    Region(README, "pager config", render_config),
    Region(RULES_DOC, "pager rules", render_rules),
)


def splice(doc: str, region: Region) -> str:
    """``doc`` with ``region``'s marked block replaced by what it renders."""
    start = doc.find(region.begin)
    end = doc.find(region.end)
    if start == -1 or end == -1:
        raise SystemExit(
            f"markers not found in {region.path} -- expected {region.begin} ... {region.end}"
        )
    return doc[:start] + region.block() + doc[end + len(region.end) :]


def rendered_files() -> dict[Path, tuple[str, str]]:
    """Each file a region lives in: (its text now, its text regenerated)."""
    out: dict[Path, tuple[str, str]] = {}
    for region in REGIONS:
        before, after = out.get(
            region.path, (region.path.read_text(encoding="utf-8"),) * 2
        )
        out[region.path] = (before, splice(after, region))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="rewrite the docs in place"
    )
    parser.add_argument("--check", action="store_true", help="fail if a doc is stale")
    args = parser.parse_args()
    if not (args.write or args.check):
        for region in REGIONS:
            print(region.block(), end="\n\n")
        return 0
    stale = 0
    for path, (before, after) in rendered_files().items():
        if before == after:
            continue
        if args.check:
            print(
                f"{path.relative_to(REPO_ROOT)} is out of date -- run: uv run python "
                "scripts/gen_hyperpager_reference.py --write",
                file=sys.stderr,
            )
            stale += 1
        else:
            path.write_text(after, encoding="utf-8")
            print(f"{path.relative_to(REPO_ROOT)}: regenerated")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
