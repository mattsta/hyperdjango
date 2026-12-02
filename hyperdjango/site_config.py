"""Site configuration for white-label app deployment.

Provides frozen dataclasses for branding, theming, and app-level settings
that can be loaded from TOML files, environment variables, or Python code.

Usage:
    from hyperdjango.site_config import SiteConfig, ThemeColors, load_site_config

    # Direct construction
    config = SiteConfig(name="MyApp", theme=ThemeColors(primary="#3b82f6"))
    app = HyperApp(site_config=config)

    # From TOML + env vars
    config = load_site_config(MySiteConfig, env_prefix="MYAPP")
    app = HyperApp(site_config=config)

    # Templates automatically get {{ site.name }}, {{ site_css }}, etc.

Thread-safe: All public functions perform reads only and return new frozen
instances. Safe to call from multiple threads concurrently.
"""

import dataclasses
import datetime
import os
import re
import threading
import tomllib
import types
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Annotated, Literal, Union, get_args, get_origin, get_type_hints

from hyperdjango.conf import (
    NONE_LITERAL,
    SECRET_KEY_MIN_LENGTH,
    SettingNotConfigured,
    _strict_float,
    _strict_int,
    get_setting,
    parse_bool,
)
from hyperdjango.immortal_compat import immortal
from hyperdjango.validation.core.model import refused_text_message
from hyperdjango.validation.core.validator import ValidationError

# Sanctioned env boundary: this module IS a config authority. It loads per-app
# SiteConfig dataclasses from their own `{PREFIX}_*` env vars + TOML — an
# app-config surface parallel to conf.py, not one of the framework's HYPER_*
# settings — so it reads os.environ directly. scripts/check_no_os_environ.py
# allowlists it alongside conf.py.


# CSS color grammar: hex colors, the rgb()/rgba()/hsl()/hsla() functions, and a
# bare keyword (named colors, transparent, currentColor, inherit). A function's
# arguments are numbers, units, percentages, commas, slashes, signs and spaces
# — and nothing else: the value lands in `:root { --x: VALUE; }` inside a
# <style> element, so an argument list that admitted any character but `)`
# (`rgb(0;} body{display:none}`) let a configured color write its own rules.
# Matched against the value as given, never a stripped copy: the value that is
# checked is the value that is written. Ends in `\Z`, not `$`, which also
# matches before a trailing newline.
_CSS_COLOR_RE = immortal(
    re.compile(
        r"(?:"
        r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})"
        r"|(?:rgba?|hsla?)\([0-9A-Za-z.,%/+\- ]*\)"
        r"|[a-zA-Z]+"
        r")\Z"
    )
)


def _validate_css_color(value: object, field_name: str) -> None:
    """Refuse anything but a CSS color, by the field's name."""
    if not isinstance(value, str) or not _CSS_COLOR_RE.match(value):
        raise ValueError(
            f"Invalid CSS color for '{field_name}': {value!r}. "
            f"Expected hex (#rrggbb), rgb(), hsl(), or named color, with no "
            f"surrounding whitespace."
        )


# What a free-form CSS value (a font stack, a size) may not hold. Font stacks
# legitimately carry commas, spaces, quotes and units ('"Helvetica Neue",
# Arial', '14px'), so the color grammar does not fit; refused instead is every
# way out of `--x: VALUE;` and out of the <style> element: the declaration and
# block delimiters, angle brackets, the backslash (a CSS escape spells any of
# those), every control character (a newline ends an unterminated string and
# resumes parsing on the next declaration), and a comment opener or closer
# (an unclosed `/*` swallows the rest of the stylesheet).
_CSS_VALUE_UNSAFE = immortal(re.compile(r"[\x00-\x1f\x7f;{}<>\\]|/\*|\*/"))


def _unterminated_quote(value: str) -> str | None:
    """The quote character a CSS value leaves open, or None."""
    open_quote: str | None = None
    for char in value:
        if open_quote is None:
            if char in "\"'":
                open_quote = char
        elif char == open_quote:
            open_quote = None
    return open_quote


def _validate_css_value(value: object, field_name: str) -> None:
    """Refuse a free-form CSS value (font family, size) that could leave its
    declaration, by the field's name.

    Text first, through the validation engine's own rule for what a string
    may hold; then the CSS grammar above; then quoting — an unterminated
    string runs to the end of the line and takes the next declaration with it.
    """
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid CSS value for '{field_name}': {value!r} is not a string."
        )
    refused = refused_text_message(value, allow_control_chars=False)
    if refused is not None:
        raise ValueError(f"Invalid CSS value for '{field_name}': {refused}.")
    if _CSS_VALUE_UNSAFE.search(value):
        raise ValueError(
            f"Invalid CSS value for '{field_name}': {value!r}. Must not contain "
            f"any of ; {{ }} < > \\, a control character, /* or */."
        )
    quote = _unterminated_quote(value)
    if quote is not None:
        raise ValueError(
            f"Invalid CSS value for '{field_name}': {value!r} leaves a {quote} "
            f"string unterminated."
        )


# The CSS writer's own guard: every character that can end a declaration, a
# block or the <style> element, or open a comment (`*`, whose `/` half a color
# needs for its alpha), is written as a CSS hex escape, so the text the writer
# emits is one declaration value whatever it was handed. The validators above
# already refuse all of them — this is what keeps a value that reached the
# writer some other way (a subclass that skipped validation, a field replaced
# after construction) inside its declaration.
_CSS_WRITER_ESCAPE = immortal(re.compile(r"[\x00-\x1f\x7f;{}<>\\*]"))


def _css_declaration_value(value: str) -> str:
    """``value`` as text that cannot leave a ``--name: VALUE;`` declaration."""
    return _CSS_WRITER_ESCAPE.sub(lambda m: f"\\{ord(m.group()):x} ", value)


# ── Tenant-editable stylesheets ──────────────────────────────────────────────
#
# A stylesheet an operator of a tenant writes (a service's per-tenant custom
# CSS) is rendered inside a <style> element of every page that tenant's users
# see. It is a whole stylesheet — selectors, blocks, declarations — so neither
# the color grammar nor the declaration-value rule fits it; what it may hold is
# a declared subset of CSS, checked at write:
#
# - no `<` (the only way out of a <style> element is `</style`), no backslash
#   (a CSS escape spells any refused character), no control character but tab,
#   newline and carriage return;
# - no at-rule but `@media`: `@import` fetches a stylesheet from anywhere,
#   `@font-face` fetches through `src`, `@namespace`/`@charset`/`@layer`
#   change how the rest is read;
# - no function but the ones below: `url()` and every image function fetch a
#   resource, and a fetch conditioned on an attribute selector
#   (`input[value^="a"] { background: url(//x/a) }`) reads the page's secrets
#   out one character at a time; `expression()` ran script in old engines;
#   `attr()` puts attribute values on screen;
# - comments, strings and blocks closed: an unclosed `/*` or string swallows
#   the rest of the sheet, an unbalanced brace leaves a block open.

#: Functions a tenant stylesheet may call: color, math, gradients, transforms,
#: timing, grid sizing and the structural pseudo-classes. Nothing that fetches.
_STYLESHEET_FUNCTIONS: frozenset[str] = frozenset(
    {
        "rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch",
        "color-mix", "calc", "min", "max", "clamp", "var",
        "linear-gradient", "radial-gradient", "conic-gradient",
        "repeating-linear-gradient", "repeating-radial-gradient",
        "repeating-conic-gradient",
        "translate", "translatex", "translatey", "translate3d", "rotate",
        "scale", "scalex", "scaley", "skew", "skewx", "skewy", "matrix",
        "perspective", "cubic-bezier", "steps", "repeat", "minmax",
        "fit-content",
        "not", "is", "where", "has", "nth-child", "nth-last-child",
        "nth-of-type", "nth-last-of-type", "lang", "dir",
    }
)  # fmt: skip

#: At-rules a tenant stylesheet may open.
_STYLESHEET_AT_RULES: frozenset[str] = frozenset({"media"})

#: The longest tenant stylesheet accepted, in characters.
CSS_STYLESHEET_MAX_LENGTH = 64 * 1024

_STYLESHEET_UNSAFE = immortal(re.compile(r"[<\\\x7f]"))
_CSS_IDENT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_")


def _stylesheet_refusal(sheet: str) -> str | None:
    """Why ``sheet`` is outside the tenant stylesheet subset, or None."""
    if len(sheet) > CSS_STYLESHEET_MAX_LENGTH:
        return f"it is longer than {CSS_STYLESHEET_MAX_LENGTH} characters"
    refused = refused_text_message(sheet, allow_control_chars=False)
    if refused is not None:
        return refused
    unsafe = _STYLESHEET_UNSAFE.search(sheet)
    if unsafe is not None:
        return f"it contains {unsafe.group()!r}, which may not appear in it"
    depth = 0
    quote = ""
    i = 0
    n = len(sheet)
    while i < n:
        char = sheet[i]
        if quote:
            if char == quote:
                quote = ""
            elif char in "\r\n":
                return "a string is left unterminated at a line end"
            i += 1
            continue
        if char == "/" and sheet.startswith("/*", i):
            end = sheet.find("*/", i + 2)
            if end < 0:
                return "a /* comment is never closed"
            i = end + 2
            continue
        if char in "\"'":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return "a } closes a block that was never opened"
        elif char == "@":
            start = i + 1
            while start < n and sheet[start].lower() in _CSS_IDENT_CHARS:
                start += 1
            name = sheet[i + 1 : start].lower()
            if name not in _STYLESHEET_AT_RULES:
                return f"the at-rule @{name} is not allowed (only @media)"
            i = start
            continue
        elif char == "(":
            start = i
            while start > 0 and sheet[start - 1].lower() in _CSS_IDENT_CHARS:
                start -= 1
            name = sheet[start:i].lower()
            if name and name not in _STYLESHEET_FUNCTIONS:
                return f"the function {name}() is not allowed"
        i += 1
    if quote:
        return f"a {quote} string is never closed"
    if depth:
        return "a { block is never closed"
    return None


def validate_css_stylesheet(value: object, field_name: str) -> None:
    """Refuse a tenant stylesheet outside the declared CSS subset, by the
    field's name (the grammar is described above)."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid stylesheet for '{field_name}': {value!r} is not a string."
        )
    refusal = _stylesheet_refusal(value)
    if refusal is not None:
        raise ValueError(f"Invalid stylesheet for '{field_name}': {refusal}.")


def style_element_text(sheet: str) -> str:
    """``sheet`` as text that cannot end the ``<style>`` element it is written
    into: every ``<`` becomes the CSS escape ``\\3c ``.

    The writer's own guard, like the declaration writer's: a stylesheet that
    passed :func:`validate_css_stylesheet` holds no ``<`` and comes back
    unchanged, and one that reached the page some other way still cannot
    close the element or open markup of its own. The result is meant to be
    written unescaped (``|safe``) — HTML-escaping it inside a raw-text element
    would only corrupt the CSS (``>`` combinators, quoted strings).
    """
    if "<" not in sheet:
        return sheet
    return sheet.replace("<", "\\3c ")


# ── The same grammars, as field types ────────────────────────────────────────
#
# For a model or form that stores what the site configuration renders — a
# tenant's colours, fonts and stylesheet — so a value is refused where it is
# written, by the field's name, and never reaches a render that would refuse
# it (or worse, emit it). Each is ``Annotated[str, <validator>]``: the
# validation engine runs it at construction and at every write.


@dataclass(frozen=True, slots=True)
class _CSSColorValidator:
    def validate(self, value: object, field_name: str = "value") -> str:
        try:
            _validate_css_color(value, field_name)
        except ValueError as exc:
            raise ValidationError(field_name, str(exc)) from None
        return value


@dataclass(frozen=True, slots=True)
class _CSSValueValidator:
    def validate(self, value: object, field_name: str = "value") -> str:
        try:
            _validate_css_value(value, field_name)
        except ValueError as exc:
            raise ValidationError(field_name, str(exc)) from None
        return value


@dataclass(frozen=True, slots=True)
class _CSSStylesheetValidator:
    def validate(self, value: object, field_name: str = "value") -> str:
        try:
            validate_css_stylesheet(value, field_name)
        except ValueError as exc:
            raise ValidationError(field_name, str(exc)) from None
        return value


#: A CSS color, by the grammar ``ThemeColors`` enforces.
CSSColor = Annotated[str, _CSSColorValidator()]
#: A free-form CSS value (a font stack, a size), by the rule ``SiteConfig``
#: enforces on its font fields.
CSSValue = Annotated[str, _CSSValueValidator()]
#: A tenant-editable stylesheet in the declared subset above.
CSSStylesheet = Annotated[str, _CSSStylesheetValidator()]


@dataclass(frozen=True, slots=True)
class ThemeColors:
    """CSS color palette for site theming.

    All fields are CSS color strings validated against injection attacks.
    The ``to_css_vars()`` method generates a ``:root { ... }`` CSS block
    that templates inject into ``<head>``.
    """

    primary: str = "#1a73e8"
    primary_dark: str = "#1557b0"
    background: str = "#ffffff"
    surface: str = "#f8f9fa"
    text: str = "#333333"
    text_secondary: str = "#6b7280"
    border: str = "#e5e7eb"
    success: str = "#22c55e"
    warning: str = "#f59e0b"
    danger: str = "#dc2626"
    link: str = "#1a73e8"
    # Per-prefix render cache. The instance is FROZEN, so a rendered block is
    # immutable for its lifetime — yet ``{{ site_css }}`` asked for it on
    # every request, rebuilding the same string through fields() reflection
    # each time (measured 6+ us/request on the hypernews cached index). The
    # dict's contents may mutate inside a frozen instance; identical
    # concurrent builds racing into it are benign (last-write-wins, same
    # value). Excluded from compare so frozen-dataclass hashing is untouched.
    _css_vars_cache: dict[str, str] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate all color fields to prevent CSS injection."""
        for f in fields(self):
            if f.name.startswith("_"):
                continue
            _validate_css_color(object.__getattribute__(self, f.name), f.name)

    def to_css_vars(self, prefix: str = "") -> str:
        """Generate a CSS ``:root`` block with custom properties.

        Cached per prefix — the instance is frozen, so the block never
        changes after construction.

        Args:
            prefix: Optional prefix for variable names (e.g., "hn" -> ``--hn-primary``).

        Returns:
            CSS string like ``:root { --primary: #1a73e8; --danger: #dc2626; }``
        """
        cached = self._css_vars_cache.get(prefix)
        if cached is not None:
            return cached
        pfx = f"{prefix}-" if prefix else ""
        lines = []
        for f in fields(self):
            if f.name.startswith("_"):
                continue
            # Use object.__getattribute__ — frozen slotted dataclass, no __dict__
            val = _css_declaration_value(object.__getattribute__(self, f.name))
            lines.append(f"  --{pfx}{f.name.replace('_', '-')}: {val};")
        css = ":root {\n" + "\n".join(lines) + "\n}"
        self._css_vars_cache[prefix] = css
        return css


@dataclass(frozen=True, slots=True)
class SiteConfig:
    """Base site configuration for white-label app deployment.

    Subclass this with app-specific fields. All defaults produce the
    current hardcoded behavior, so deploying without a config file
    changes nothing.

    Templates access fields via ``{{ site.name }}``, ``{{ site.tagline }}``, etc.
    CSS custom properties are available via ``{{ site_css }}``.
    """

    name: str = "HyperDjango"
    """The product name the pages and titles show."""
    tagline: str = ""
    """A line shown under the name."""
    logo_icon: str = ""
    """A short text or emoji mark shown beside the name when there is no logo."""
    logo_url: str = ""
    """The logo image's URL; empty: none."""
    favicon_url: str = ""
    """The favicon's URL; empty: the default."""
    footer_text: str = "Powered by HyperDjango"
    """The pages' footer."""
    theme: ThemeColors = field(default_factory=ThemeColors)
    """The colour palette (a ``[theme]`` table in ``site.toml``)."""
    font_family: str = "Inter, system-ui, sans-serif"
    """The pages' CSS font stack."""
    base_font_size: str = "14px"
    """The pages' base CSS font size."""
    # Same per-prefix render cache as ThemeColors — see the note there.
    _css_vars_cache: dict[str, str] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate free-form CSS values (fonts) to prevent CSS injection."""
        if self.font_family:
            _validate_css_value(self.font_family, "font_family")
        if self.base_font_size:
            _validate_css_value(self.base_font_size, "base_font_size")

    def to_css_vars(self, prefix: str = "") -> str:
        """Generate the full site CSS ``:root`` block: theme colors + fonts.

        Extends ``theme.to_css_vars()`` with ``--font-family`` and
        ``--base-font-size`` custom properties (emitted only when set), so
        ``{{ site_css }}`` carries the configured typography rather than colors
        alone. Emitted as an additional ``:root`` block, which merges with the
        theme block per the CSS cascade.

        Args:
            prefix: Optional prefix for variable names (e.g., "hn" ->
                ``--hn-font-family``). Applied to both colors and fonts.

        Returns:
            CSS string containing one or two ``:root { ... }`` blocks.
        """
        cached = self._css_vars_cache.get(prefix)
        if cached is not None:
            return cached
        css = self.theme.to_css_vars(prefix)
        pfx = f"{prefix}-" if prefix else ""
        font_lines = []
        if self.font_family:
            family = _css_declaration_value(self.font_family)
            font_lines.append(f"  --{pfx}font-family: {family};")
        if self.base_font_size:
            size = _css_declaration_value(self.base_font_size)
            font_lines.append(f"  --{pfx}base-font-size: {size};")
        if font_lines:
            css += "\n:root {\n" + "\n".join(font_lines) + "\n}"
        self._css_vars_cache[prefix] = css
        return css


# ── Secret fields ─────────────────────────────────────────────────────────────
#
# A site config is where a service keeps the credentials it owns — a token for
# the hub it publishes to, a key for an upstream it calls. Such a field has a
# value in source (empty, or a development stand-in so a fresh checkout runs),
# and nothing told that value apart from a deployed one: a production process
# booted on the committed stand-in, which every reader of the repository
# holds. A secret field is declared as one, and the loader refuses a
# committed, placeholder or short value whenever DEBUG is off.

#: Values no deployment chose — the spellings of "fill this in" and of the
#: platform's own test constants. Compared case-insensitively.
KNOWN_PLACEHOLDER_SECRETS: frozenset[str] = frozenset(
    {
        "changeme",
        "change-me",
        "change_me",
        "secret",
        "default",
        "password",
        "placeholder",
        "example",
        "dev",
        "test",
        "xxx",
    }
)

#: Fragments that mark a value as a stand-in wherever they appear in it.
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "change-me",
    "changeme",
    "change_me",
    "placeholder",
    "dev-only",
    "for-tests-only",
    "insecure",
    "not-a-secret",
)

_SECRET_METADATA_KEY = "hyperdjango.site_config.secret"


@dataclass(frozen=True, slots=True)
class SecretSpec:
    """What a secret site-config field requires of its value in production.

    ``committed`` is the value written in the source (the field's default);
    ``required`` refuses an empty value, which otherwise means the feature the
    secret unlocks is off.
    """

    committed: str
    min_length: int
    required: bool


class SiteConfigSecretError(SettingNotConfigured):
    """A secret site-config field resolved to a value no deployment chose.

    Raised by :func:`load_site_config` with DEBUG off. The message names the
    field, where the value came from (the environment variable, the TOML file,
    or the source default) and the variable that sets it.
    """


def SecretField(  # noqa: N802 — a field declaration, spelled like Field()
    default: str = "",
    *,
    min_length: int = SECRET_KEY_MIN_LENGTH,
    required: bool = False,
) -> str:
    """Declare a site-config field that holds a secret.

    ``default`` is what the source commits — empty, or a stand-in that lets a
    development checkout run. With DEBUG off, :func:`load_site_config` refuses
    the field (:class:`SiteConfigSecretError`, naming the variable that sets
    it) when its value is that committed default, a known placeholder, or
    shorter than ``min_length``; an empty value is refused only when
    ``required``. The field is left out of the config's ``repr``.
    """
    return field(
        default=default,
        repr=False,
        metadata={
            _SECRET_METADATA_KEY: SecretSpec(
                committed=default, min_length=min_length, required=required
            )
        },
    )


def secret_spec(config_field: dataclasses.Field[str]) -> SecretSpec | None:
    """The :class:`SecretSpec` a field was declared with, or None."""
    return config_field.metadata.get(_SECRET_METADATA_KEY)


def secret_refusal(value: str, spec: SecretSpec) -> str | None:
    """Why ``value`` cannot be the secret ``spec`` declares, or None.

    The one rule for a secret site-config value outside DEBUG.
    """
    if not value:
        return "empty, and the field is required" if spec.required else None
    if spec.committed and value == spec.committed:
        return "the development default committed in the source"
    lowered = value.strip().lower()
    if lowered in KNOWN_PLACEHOLDER_SECRETS or any(
        marker in lowered for marker in _PLACEHOLDER_MARKERS
    ):
        return "a placeholder, not a secret"
    if len(value) < spec.min_length:
        return f"only {len(value)} characters; at least {spec.min_length} are required"
    return None


@dataclass(frozen=True, slots=True)
class SiteSecretReading:
    """One secret field as the latest load of its site config resolved it.

    ``refusal`` is :func:`secret_refusal`'s answer whatever DEBUG is, so a
    development process can see what a production one would refuse; the value
    itself is never kept.
    """

    owner: str
    field: str
    source: str
    env_key: str
    refusal: str | None


#: The latest reading of every secret field a load has resolved in this
#: process, keyed by (config class, field). Written only while a site config
#: loads — at import, never per request — and read by ``hyper doctor``'s
#: ``security/site_secrets`` check.
_secret_readings: dict[tuple[str, str], SiteSecretReading] = {}
_secret_readings_lock = threading.Lock()


def site_secret_readings() -> tuple[SiteSecretReading, ...]:
    """Every secret site-config field loaded in this process, as last read."""
    with _secret_readings_lock:
        return tuple(_secret_readings.values())


def _refuse_weak_secret(
    config_field: dataclasses.Field[str],
    value: object,
    source: str,
    env_key: str,
    owner: str,
) -> None:
    """Record a secret field's reading; with DEBUG off, raise
    :class:`SiteConfigSecretError` for a weak value."""
    spec = secret_spec(config_field)
    if spec is None:
        return
    refusal = secret_refusal(value if isinstance(value, str) else "", spec)
    reading = SiteSecretReading(
        owner=owner,
        field=config_field.name,
        source=source,
        env_key=env_key,
        refusal=refusal,
    )
    with _secret_readings_lock:
        _secret_readings[(owner, config_field.name)] = reading
    if refusal is None or get_setting("DEBUG"):
        return
    raise SiteConfigSecretError(
        f"{owner}.{config_field.name} ({source}) is {refusal}. It is a secret "
        f"and DEBUG is off: set {env_key} to a value this deployment chose "
        f"(python -c 'import secrets; print(secrets.token_urlsafe(32))')."
    )


def load_site_config[T](
    config_cls: type[T],
    env_prefix: str,
    config_path: Path | None = None,
) -> T:
    """Load a SiteConfig subclass from TOML file + env vars + defaults.

    Resolution order (highest wins):
      1. Environment variables (``{ENV_PREFIX}_{FIELD_NAME}``)
      2. TOML config file (if ``config_path`` provided or auto-detected)
      3. Dataclass field defaults

    A ``${NAME}`` in a string value of the file is the environment variable
    ``NAME``'s value, an unset one refused by name and ``$${`` a literal
    ``${`` (:func:`expand_env_references`).

    Nested dataclasses (like ``theme: ThemeColors``) are loaded from
    TOML sections and env vars with double prefix:
    ``{ENV_PREFIX}_THEME_PRIMARY=#ff6600``.

    Only simple scalar types (str, int, float, bool) can be loaded from
    env vars. Complex types (tuples, nested dataclasses) must use TOML
    or Python construction.

    Args:
        config_cls: A frozen dataclass type (subclass of SiteConfig).
        env_prefix: Env var prefix, e.g. ``"HYPERNEWS"`` -> ``HYPERNEWS_NAME``.
        config_path: Path to a TOML file. If explicitly provided and the
                     file does not exist, raises ``FileNotFoundError``.
                     If None, no TOML file is loaded.

    Returns:
        A fully constructed config instance.

    Raises:
        FileNotFoundError: If config_path is provided but doesn't exist.
        ValueError: If the TOML file is malformed or contains invalid values.
    """
    # Phase 1: Load TOML values
    toml_data: dict[str, TomlValue] = {}
    if config_path is not None:
        if not config_path.exists():
            raise FileNotFoundError(f"Site config file not found: {config_path}")
        try:
            with config_path.open("rb") as f:
                toml_data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"Invalid TOML in {config_path}: {e}") from e
        toml_data = expand_env_references(toml_data, str(config_path))

    # Phase 2: defaults -> TOML -> env vars, every key and value checked.
    where = str(config_path) if config_path is not None else "the configuration"
    return config_cls(
        **_load_fields(
            config_cls, env_prefix.upper(), toml_data, where, root=config_cls
        )
    )


#: A value as tomllib reads it: a scalar, a date/time, an array or a table.
type TomlValue = (
    str
    | int
    | float
    | bool
    | datetime.datetime
    | datetime.date
    | datetime.time
    | list[TomlValue]
    | dict[str, TomlValue]
)


#: A ``${NAME}`` reference in a config string, its ``$${`` escape, or a ``${``
#: that starts neither (no closing brace, or a name that is not one) -- the
#: last refused rather than kept, so a typo is never read as literal text.
_ENV_REFERENCE = immortal(
    re.compile(r"\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$\{[^}]*\}?")
)


class UnsetEnvironmentReference(ValueError):
    """A config value references an environment variable that is not set.

    Refused, never read as an empty string: a configuration that loads with a
    missing secret fails later, further from the cause."""

    def __init__(self, name: str, where: str) -> None:
        self.name = name
        self.where = where
        super().__init__(
            f"{where} references the environment variable {name}, which is not "
            f"set: set {name}, or write $${{{name}}} for the literal text"
        )


def _expand_string(value: str, where: str) -> str:
    def replace(match: re.Match[str]) -> str:
        text = match.group(0)
        if text == "$${":
            return "${"
        name = match.group(1)
        if name is None:
            raise ValueError(
                f"{where} holds {text!r}, which is not a ${{NAME}} reference "
                f"(NAME is letters, digits and underscores, not starting with a "
                f"digit, closed by '}}'); write $${{ for a literal '${{'"
            )
        resolved = os.environ.get(name)
        if resolved is None:
            raise UnsetEnvironmentReference(name, where)
        return resolved

    return _ENV_REFERENCE.sub(replace, value) if "${" in value else value


def _expand_value(value: TomlValue, where: str) -> TomlValue:
    if isinstance(value, str):
        return _expand_string(value, where)
    if isinstance(value, dict):
        return {
            key: _expand_value(inner, f"{where}.{key}") for key, inner in value.items()
        }
    if isinstance(value, list):
        return [_expand_value(inner, f"{where}[{i}]") for i, inner in enumerate(value)]
    return value


def environment_variables(env_prefix: str) -> tuple[str, ...]:
    """The names of the environment variables set under ``{env_prefix}_``,
    sorted: what a loader checks against the keys it reads, so a variable
    that names no key is refused rather than silently read by nothing."""
    start = f"{env_prefix.upper()}_"
    return tuple(sorted(name for name in os.environ if name.startswith(start)))


def expand_env_references(
    document: dict[str, TomlValue], source: str
) -> dict[str, TomlValue]:
    """``document`` with every ``${NAME}`` in a string value replaced by the
    environment variable ``NAME``'s value -- the whole value or part of it
    (``"postgresql://app:${DB_PASSWORD}@db/app"``), in every table and array.

    ``$${`` is a literal ``${``. A variable that is not set is refused by name
    (:class:`UnsetEnvironmentReference`, never an empty string), and so is a
    ``${`` that is not a reference. A value read from the environment is
    inserted as it is: it is not expanded again, and the result is a string
    (a number from the environment is the ``PREFIX_FIELD`` override, which is
    typed). Keys are never expanded. ``source`` names the file in an error.

    Every config file the platform loads goes through this: the site config
    (:func:`load_site_config`, so ``jobs.toml`` too) and a command's
    ``--config`` file (:func:`hyperdjango.command_config.build_config`)."""
    return {
        key: _expand_value(value, f"{source}: `{key}`")
        for key, value in document.items()
    }


def _type_name(hint: type) -> str:
    if get_origin(hint) is Literal:
        return "one of " + ", ".join(repr(v) for v in get_args(hint))
    return hint.__name__ if isinstance(hint, type) else str(hint)


def _literal_choice(value: TomlValue, hint: type, where: str) -> str | int | bool:
    """``value`` when it is one of a ``Literal[...]`` field's choices, else a
    refusal naming ``where`` and every choice. Compared with the type too, so
    ``1`` is not the choice ``True`` and ``"1"`` is not ``1``."""
    for choice in get_args(hint):
        if type(value) is type(choice) and value == choice:
            return choice
    raise ValueError(f"{where} is {_type_name(hint)}, got {value!r}")


def _public_fields(cls: type) -> dict[str, type]:
    """A dataclass's loadable fields and their resolved types (Annotated
    unwrapped). Private fields (a render cache) are init=False internals."""
    hints = get_type_hints(cls)
    return {f.name: hints[f.name] for f in fields(cls) if not f.name.startswith("_")}


def _says_none(value: TomlValue | str, hint: type) -> bool:
    """Whether ``value`` is the platform's spelling of None
    (:data:`hyperdjango.conf.NONE_LITERAL`) for a field typed ``hint``: one
    that admits None and whose value is not text."""
    return (
        value == NONE_LITERAL
        and _optional_inner(hint) is not hint
        and _optional_inner(hint) is not str
    )


def _optional_inner(hint: type) -> type:
    """``T`` for ``T | None``; ``hint`` itself otherwise."""
    if get_origin(hint) in (Union, types.UnionType):
        inner = [a for a in get_args(hint) if a is not type(None)]
        if len(inner) == 1:
            return inner[0]
    return hint


def _refuse_unknown_keys(
    cls: type, table: dict[str, TomlValue], where: str, section: str, root: type
) -> None:
    """Refuse a key ``cls`` does not declare, naming the near miss.

    A top-level setting written after a ``[table]`` header is read by TOML as
    a key OF that table; that case names itself, because the fix is to move
    the line, not to rename it.
    """
    known = _public_fields(cls)
    for key in table:
        if key in known:
            continue
        at = f"{section}.{key}" if section else key
        folded = [name for name in known if name.lower() == key.lower()]
        if section and key in _public_fields(root):
            hint = (
                f"; `{key}` is a top-level setting written after the [{section}] "
                "header, so TOML reads it as part of that table: move it above "
                "the first [table] header"
            )
        elif folded:
            hint = f"; did you mean `{folded[0]}`?"
        else:
            hint = f"; {cls.__name__} declares {', '.join(sorted(known)) or 'none'}"
        raise ValueError(f"{where}: unknown setting `{at}`{hint}")


def _from_toml(
    value: TomlValue, hint: type, where: str, label: str, root: type
) -> TomlValue | tuple[TomlValue, ...] | frozenset[TomlValue] | None:
    """``value`` read from TOML for a field typed ``hint``, or a refusal
    naming ``label``. A TOML integer is a float field's value; a list is a
    tuple or frozenset field's; a table a nested dataclass's; an array of
    tables a tuple of nested dataclasses. ``"none"`` is None for a field that
    admits None and holds no text (:data:`hyperdjango.conf.NONE_LITERAL`)."""
    if _says_none(value, hint):
        return None
    hint = _optional_inner(hint)
    origin = get_origin(hint)
    if dataclasses.is_dataclass(hint):
        if not isinstance(value, dict):
            raise ValueError(
                f"{where}: `{label}` is a table ([{label}]), got "
                f"{type(value).__name__}: {value!r}"
            )
        return hint(**_load_fields(hint, None, value, where, root=root, section=label))
    if origin in (tuple, frozenset):
        args = get_args(hint)
        element = args[0] if args else str
        if not isinstance(value, list):
            raise ValueError(
                f"{where}: `{label}` is a list, got {type(value).__name__}: {value!r}"
            )
        items = [
            _from_toml(item, element, where, f"{label}[{i}]", root)
            for i, item in enumerate(value)
        ]
        return tuple(items) if origin is tuple else frozenset(items)
    if origin is frozendict:
        if not isinstance(value, dict):
            raise ValueError(
                f"{where}: `{label}` is a table ([{label}]), got "
                f"{type(value).__name__}: {value!r}"
            )
        return _frozen_table(value)
    if origin is Literal:
        return _literal_choice(value, hint, f"{where}: `{label}`")
    if hint is bool:
        ok = isinstance(value, bool)
    elif hint is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif hint is float:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            return float(value)
    elif hint is str:
        ok = isinstance(value, str)
    elif origin is dict or hint is dict:
        ok = isinstance(value, dict)
    else:
        return value
    if not ok:
        raise ValueError(
            f"{where}: `{label}` is {_type_name(hint)}, got "
            f"{type(value).__name__}: {value!r}"
        )
    return value


def _frozen_table(table: dict[str, TomlValue]) -> frozendict[str, TomlValue]:
    """A TOML table as a ``frozendict`` field holds it: nested tables frozen
    too and arrays as tuples, so the config stays immutable all the way down
    (and hashable, as a frozen config is)."""

    def freeze(value: TomlValue) -> TomlValue:
        if isinstance(value, dict):
            return _frozen_table(value)
        if isinstance(value, list):
            return tuple(freeze(item) for item in value)
        return value

    return frozendict({key: freeze(item) for key, item in table.items()})


def _load_fields(
    cls: type,
    env_prefix: str | None,
    table: dict[str, TomlValue],
    where: str,
    *,
    root: type,
    section: str = "",
) -> dict[str, TomlValue | tuple[TomlValue, ...] | frozenset[TomlValue] | None]:
    """The constructor arguments of ``cls`` from env vars (when
    ``env_prefix`` is given), then ``table``, then defaults; every key in
    ``table`` declared, every value its field's type."""
    _refuse_unknown_keys(cls, table, where, section, root)
    kwargs: dict[
        str, TomlValue | tuple[TomlValue, ...] | frozenset[TomlValue] | None
    ] = {}
    declared = {f.name: f for f in fields(cls)}
    for name, hint in _public_fields(cls).items():
        f = declared[name]
        label = f"{section}.{name}" if section else name
        env_key = f"{env_prefix}_{name.upper()}" if env_prefix else ""
        scalar = _optional_inner(hint)
        if dataclasses.is_dataclass(scalar):
            nested = table.get(name, {})
            if not isinstance(nested, dict):
                raise ValueError(
                    f"{where}: `{label}` is a table ([{label}]), got "
                    f"{type(nested).__name__}: {nested!r}"
                )
            nested_kwargs = _load_fields(
                scalar, env_key or None, nested, where, root=root, section=label
            )
            if nested_kwargs or name in table:
                kwargs[name] = scalar(**nested_kwargs)
            continue
        env_val = os.environ.get(env_key) if env_key else None
        if env_val is not None and _says_none(env_val, hint):
            value = None
            source = f"from the environment variable {env_key}"
        elif env_val is not None and get_origin(scalar) in (tuple, frozenset):
            value = _from_env_array(env_val, hint, env_key, label, root)
            source = f"from the environment variable {env_key}"
        elif env_val is not None:
            value = _coerce(env_val, scalar, env_key)
            source = f"from the environment variable {env_key}"
        elif name in table:
            value = _from_toml(table[name], hint, where, label, root)
            source = f"from {where} [{label}]"
        else:
            _refuse_weak_secret(
                f, f.default, "the default in the source", env_key, cls.__name__
            )
            continue
        _refuse_weak_secret(f, value, source, env_key, cls.__name__)
        kwargs[name] = value
    return kwargs


def _from_env_array(
    raw: str, hint: type, env_key: str, label: str, root: type
) -> TomlValue | tuple[TomlValue, ...] | frozenset[TomlValue]:
    """A tuple or frozenset field's value from its environment variable: a
    TOML array, the spelling the file takes (``["mail", "sms"]``), read by
    the same typed reader. A comma-separated string is not guessed at -- a
    value may hold a comma -- and anything but exactly one array is refused
    naming the variable."""
    where = f"the environment variable {env_key}"
    try:
        document = tomllib.loads(f"value = {raw}")
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f'{where}={raw!r}: a list is a TOML array, e.g. ["a", "b"] ({exc})'
        ) from exc
    if set(document) != {"value"} or not isinstance(document["value"], list):
        raise ValueError(f'{where}={raw!r}: a list is ONE TOML array, e.g. ["a", "b"]')
    return _from_toml(document["value"], hint, where, label, root)


def _coerce(value: str, target_type: type, env_key: str) -> int | float | bool | str:
    """Coerce a string env var value to the target type.

    Only simple scalar types are read here, and a ``Literal[...]`` of
    strings (the variable must spell one of the choices; a tuple or
    frozenset field is a TOML array, :func:`_from_env_array`; a nested
    dataclass is its own variables). Anything else raises TypeError with
    guidance.

    Numbers are read by the same strict parsers as every framework setting:
    ``int()`` takes ``1_000``, `` 5 `` and digits from other scripts, and
    ``float()`` takes ``nan`` and ``inf`` — spellings nobody meant as a
    configured number. A refused value raises ``ValueError`` naming the
    variable.
    """
    if target_type is int or target_type is float:
        parse = _strict_int if target_type is int else _strict_float
        try:
            return parse(value, allow_negative=True)
        except ValueError as exc:
            raise ValueError(f"{env_key}={value!r}: {exc}") from exc
    if target_type is bool:
        try:
            return parse_bool(value)
        except ValueError as exc:
            raise ValueError(f"{env_key}: {exc}") from exc
    if target_type is str:
        return value
    if get_origin(target_type) is Literal:
        # A variable is text, so only a string choice can be spelled in one.
        return _literal_choice(value, target_type, env_key)

    # Reject complex types from env vars with a clear message
    raise TypeError(
        f"Cannot load complex type {target_type} from env var {env_key}. "
        f"Use a TOML config file or Python construction instead."
    )


def config_from_table[T](
    config_cls: type[T],
    env_prefix: str | None,
    table: dict[str, TomlValue],
    where: str,
) -> T:
    """``config_cls`` from a parsed TOML ``table``, its environment variables
    (``{env_prefix}_{FIELD}``, when a prefix is given) and its defaults --
    :func:`load_site_config`'s rules (environment over table over default,
    every key declared, every value its field's type), for a caller that
    reads the file itself (a command's configuration,
    :mod:`hyperdjango.command_config`). ``where`` names the source in errors.
    """
    return config_cls(
        **_load_fields(config_cls, env_prefix, table, where, root=config_cls)
    )
