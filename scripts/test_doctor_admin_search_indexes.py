# hyper-test: unit
"""``hyper doctor --app`` names admin search columns no trigram index serves.

What was missing. The admin changelist searches every searchable column (by
default every ``str`` field) with ``col::text ILIKE '%q%'``: a substring match
only a ``gin_trgm_ops`` index serves, so without one each search reads the
whole table. Nothing reported which columns those were. A boot warning would
fire on nearly every application (the default search set is every text
field); the question is the doctor's. The admin owns what it searches
(``HyperAdmin.unindexed_search_columns``); ``perf/admin_search_indexes`` finds
the panels an application mounts through the router's handlers — each panel
registers its pages as its own bound methods — so the application carries no
new attribute.

What this proves: a column with a ``Meta.indexes`` trigram index, and one with
a ``Meta.search`` trigram part, are served; an unindexed default search column
is named; ``search_fields`` narrows what is judged; a panel under a second
prefix is found too; an app with no admin, and a run naming no app, SKIP; an
app whose every search column is indexed PASSes.

Peak RSS: about 0.2 GB.
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.doctor._checks_perf import check_admin_search_indexes
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.postgres import SearchSpec
from hyperdjango.testkit import check, finish, run_main

_KEY = "doctor-admin-search-indexes-test-key-0123456789"


class TrigramBook(TimestampMixin, Model):
    class Meta:
        table = "doctor_trgm_books"
        indexes = [Index(fields=("title",), using="gin", opclasses=("gin_trgm_ops",))]

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    blurb: str = Field(default="")


class SearchedAuthor(TimestampMixin, Model):
    class Meta:
        table = "doctor_trgm_authors"
        search = SearchSpec(fields=("name",), trigram=("name",))

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


def _result(app: HyperApp | None):
    results = check_admin_search_indexes(DoctorContext(app=app))
    return results[0]


def test_reports_the_unindexed_columns() -> None:
    print("\n── a panel with indexed and unindexed search columns ──")
    app = HyperApp(title="doctor-search")
    admin = HyperAdmin(app, secret_key=_KEY)
    admin.register(TrigramBook)
    admin.register(SearchedAuthor)
    gaps = {(g.model, g.column) for g in admin.unindexed_search_columns()}
    check(
        "an unindexed default search column is named; indexed ones are not",
        gaps == {("TrigramBook", "blurb")},
        str(gaps),
    )
    result = _result(app)
    check(
        "the doctor WARNs naming it",
        result.status is CheckStatus.WARN and "TrigramBook.blurb" in result.detail,
        f"{result.status} {result.detail}",
    )


def test_search_fields_narrow_what_is_judged() -> None:
    print("\n── search_fields ──")
    app = HyperApp(title="doctor-search-narrow")
    admin = HyperAdmin(app, secret_key=_KEY)
    admin.register(TrigramBook, search_fields=["title"])
    admin.register(SearchedAuthor)
    check("narrowed to indexed columns: PASS", _result(app).status is CheckStatus.PASS)


def test_every_panel_is_found() -> None:
    print("\n── two panels ──")
    app = HyperApp(title="doctor-search-two")
    first = HyperAdmin(app, secret_key=_KEY)
    first.register(SearchedAuthor)
    second = HyperAdmin(app, prefix="/staff", secret_key=_KEY)
    second.register(TrigramBook)
    result = _result(app)
    check(
        "the second prefix's panel is judged too",
        result.status is CheckStatus.WARN and "TrigramBook.blurb" in result.detail,
        f"{result.status} {result.detail}",
    )


def test_skips() -> None:
    print("\n── nothing to judge ──")
    check("no app named: SKIP", _result(None).status is CheckStatus.SKIP)
    check(
        "an app with no admin: SKIP",
        _result(HyperApp(title="doctor-no-admin")).status is CheckStatus.SKIP,
    )


def main() -> int:
    test_reports_the_unindexed_columns()
    test_search_fields_narrow_what_is_judged()
    test_every_panel_is_found()
    test_skips()
    return finish()


if __name__ == "__main__":
    run_main(main)
