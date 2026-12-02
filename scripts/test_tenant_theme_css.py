# hyper-test: db_isolated
"""A tenant's theme is refused at write, and its stylesheet cannot leave <style>.

What was wrong, and why it mattered:

- HyperTicket's ``TenantTheme`` stored its colours and fonts as bare ``str``.
  ``build_themed_context`` overlays them onto the site configuration with
  ``dataclasses.replace``, and ``ThemeColors`` refuses a bad colour when it is
  built — so a colour an admin saved as ``rgb(0;}`` or ``red; x`` was accepted
  by the write and then raised on every page render of that tenant: a stored
  row that 500s the portal, reported far from where it was typed.
- ``custom_css`` went into ``<style>{{ custom_css }}</style>`` as tenant text
  with no grammar at all. Autoescaping kept ``</style>`` out only by turning
  every ``>`` and quote into an entity (so a child combinator or a quoted
  font name was corrupt CSS), and nothing stopped the rules it should not
  write: ``@import`` of a foreign sheet, or ``url()`` fetches keyed on
  attribute selectors, which read a page's secrets out of its inputs.

What the test proves:

- a breakout colour, a padded colour, a font with an escape and a breakout
  stylesheet are refused by the field's name at construction; a bad colour
  assigned after load is refused at ``save()`` and a bad stylesheet at a
  set-based ``update()`` — and the stored row keeps its good values;
- the stylesheet grammar refuses ``</style>`` markup, ``@import``, ``url()``
  keyed on an attribute selector, ``expression()``, an escape, an unclosed
  comment, an unclosed string and an unbalanced block, and accepts a real
  sheet with child combinators, quoted strings, ``@media`` and ``calc()``;
- rendered the way ``base.html`` renders it, an accepted sheet reaches the
  page byte for byte, and a breakout payload that reached the writer without
  validation still yields exactly one ``</style>`` — the template's own.

Run: uv run hyper-test tenant_theme_css
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.site_config import style_element_text, validate_css_stylesheet
from hyperdjango.templating import TemplateEngine
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core.validator import ValidationErrors
from services.hyperticket.models import TenantTheme

DB_URL = isolated_database_url()

BREAKOUT_COLOR = "rgb(0;} body{display:none}"
BREAKOUT_SHEET = "</style><script>alert(1)</script><style>"
GOOD_SHEET = (
    '.header > a { color: #fff; font-family: "Helvetica Neue", Arial; }\n'
    "/* narrow screens */\n"
    "@media (max-width: 600px) { .card:not(.wide) { margin: calc(1rem + 2px); } }\n"
)

REFUSED_SHEETS = {
    "closing the style element": BREAKOUT_SHEET,
    "@import of a foreign sheet": '@import "https://evil.example/x.css";',
    "a url() keyed on an attribute selector": (
        'input[value^="a"] { background: url(https://evil.example/a); }'
    ),
    "expression()": "div { width: expression(alert(1)); }",
    "a CSS escape": ".a { content: '\\3c'; }",
    "an unclosed comment": ".a { color: red; } /* the rest",
    "an unclosed string": '.a { content: "open; }',
    "an unbalanced block": ".a { color: red; ",
    "an extra closing brace": ".a { color: red; } }",
}


def _field_errors(exc: ValidationErrors) -> set[str]:
    return {error.field for error in exc.errors}


def _refused_fields(build) -> set[str]:
    try:
        build()
    except ValidationErrors as exc:
        return _field_errors(exc)
    return set()


async def _refused_fields_async(call) -> set[str]:
    try:
        await call()
    except ValidationErrors as exc:
        return _field_errors(exc)
    return set()


def test_construction_refuses() -> None:
    cases = {
        "primary_color": {"primary_color": BREAKOUT_COLOR},
        "text_color": {"text_color": " #fff"},
        "font_family": {"font_family": "Inter\\3b x"},
        "custom_css": {"custom_css": BREAKOUT_SHEET},
    }
    for field, kwargs in cases.items():
        refused = _refused_fields(lambda kw=kwargs: TenantTheme(tenant_id=1, **kw))
        check(
            f"constructing a theme with a bad {field} is refused by its name",
            field in refused,
            repr(refused),
        )
    good = TenantTheme(
        tenant_id=1, primary_color="rgb(10, 20, 30)", custom_css=GOOD_SHEET
    )
    check("a real colour and stylesheet are accepted", good.custom_css == GOOD_SHEET)


async def test_writes_refuse() -> None:
    with tenant_context(tenant_id=1):
        theme = TenantTheme(primary_color="#123456")
        await theme.save()
        theme.primary_color = BREAKOUT_COLOR
        refused = await _refused_fields_async(theme.save)
        check(
            "save() of an assigned bad colour is refused by name",
            "primary_color" in refused,
            repr(refused),
        )
        refused = await _refused_fields_async(
            lambda: TenantTheme.objects.filter(id=theme.id).update(
                custom_css="@import url(https://evil.example/x.css);"
            )
        )
        check(
            "a set-based update of a bad stylesheet is refused by name",
            "custom_css" in refused,
            repr(refused),
        )
        stored = await TenantTheme.objects.filter(id=theme.id).first()
    check(
        "the stored row keeps its good values",
        stored is not None
        and stored.primary_color == "#123456"
        and stored.custom_css == "",
        repr(stored),
    )


def test_stylesheet_grammar() -> None:
    for what, sheet in REFUSED_SHEETS.items():
        message = ""
        try:
            validate_css_stylesheet(sheet, "custom_css")
        except ValueError as exc:
            message = str(exc)
        check(
            f"the stylesheet grammar refuses {what}",
            "custom_css" in message,
            message or "accepted",
        )
    accepted = True
    try:
        validate_css_stylesheet(GOOD_SHEET, "custom_css")
    except ValueError:
        accepted = False
    check(
        "a real sheet with combinators, strings, @media and calc() is accepted",
        accepted,
    )


def test_rendered_into_style() -> None:
    engine = TemplateEngine()
    source = "{% if custom_css %}<style>{{ custom_css|safe }}</style>{% endif %}"
    page = engine.render_string(source, {"custom_css": style_element_text(GOOD_SHEET)})
    check(
        "an accepted sheet reaches the page byte for byte",
        page == f"<style>{GOOD_SHEET}</style>",
        repr(page),
    )
    page = engine.render_string(
        source, {"custom_css": style_element_text(BREAKOUT_SHEET)}
    )
    check(
        "a breakout that skipped validation cannot close the element",
        page.lower().count("</style") == 1 and "<script" not in page.lower(),
        repr(page),
    )


async def run_tests() -> None:
    print("\n── construction ──")
    test_construction_refuses()
    print("\n── stylesheet grammar ──")
    test_stylesheet_grammar()
    print("\n── render ──")
    test_rendered_into_style()
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(TenantTheme, db=db)
        print("\n── writes ──")
        await test_writes_refuse()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
