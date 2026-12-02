"""Gate: the published site's navigation reaches every page, and only pages.

What was wrong. ``mkdocs.yml``'s nav named a ``checks.md`` that no longer
existed (the checks framework was replaced by the doctor), eight pages were in
no nav section (HyperPager, messaging, deadlines, webhooks, notifications,
one-time links, IRX, chat templates), and the job engine's reference and
HyperPager's reference and operations guide lived beside their code
(``services/pyjobby/docs/``, ``services/hyperpager/``) where the site could not
reach them -- so a reader on the jobs page had links to files the site does
not have.

What this holds:

* every nav entry is a page: a file under ``docs/`` or a page the
  ``scripts/mkdocs_service_docs.py`` hook publishes from beside its code;
* every page under ``docs/`` (but ``internal/``) is in the nav;
* every file of the job engine's reference and HyperPager's two documents is
  published by the hook, and every published page is in the nav;
* no published page takes a path (or, for a README, the directory URL) a page
  under ``docs/`` already has.
"""

import sys
from collections.abc import Iterator
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import shipped  # noqa: E402
from mkdocs_service_docs import MIRRORS  # noqa: E402

#: The documents published from beside their code.
PUBLISHED_SOURCES: tuple[Path, ...] = (
    *shipped(REPO_ROOT / "services" / "pyjobby" / "docs", "*.md"),
    REPO_ROOT / "services" / "hyperpager" / "README.md",
    REPO_ROOT / "services" / "hyperpager" / "OPERATIONS.md",
)


def _nav_pages(node: object) -> Iterator[str]:
    """Every page path the nav names, depth first."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from _nav_pages(item)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _nav_pages(value)


def _nav() -> list[str]:
    config = yaml.safe_load((REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
    return list(_nav_pages(config["nav"]))


#: Every page under docs/ the repository ships (but internal/), read once:
#: each ``shipped`` call asks git.
DOC_PAGES: frozenset[str] = frozenset(
    str(p.relative_to(DOCS))
    for p in shipped(DOCS, "*.md")
    if p.relative_to(DOCS).parts[0] not in ("internal", "_overrides")
)


def _doc_pages() -> frozenset[str]:
    return DOC_PAGES


def test_every_nav_entry_is_a_page() -> None:
    published = {m.site for m in MIRRORS}
    missing = [p for p in _nav() if p not in _doc_pages() and p not in published]
    assert not missing, f"mkdocs.yml nav names pages that do not exist: {missing}"


def test_every_doc_page_is_in_the_nav() -> None:
    unlisted = sorted(_doc_pages() - set(_nav()))
    assert not unlisted, (
        f"pages under docs/ the site's navigation does not reach: {unlisted} — "
        "add each to a section of mkdocs.yml's nav"
    )


def test_every_service_document_is_published_and_listed() -> None:
    sources = {m.source for m in MIRRORS}
    unpublished = sorted(
        str(p.relative_to(REPO_ROOT))
        for p in PUBLISHED_SOURCES
        if str(p.relative_to(REPO_ROOT)) not in sources
    )
    assert not unpublished, (
        f"service documents the site does not publish: {unpublished} — add each "
        "to MIRRORS in scripts/mkdocs_service_docs.py"
    )
    nav = set(_nav())
    unlisted = sorted(m.site for m in MIRRORS if m.site not in nav)
    assert not unlisted, f"published pages missing from the nav: {unlisted}"


def test_no_published_page_shadows_a_doc_page() -> None:
    docs = _doc_pages()
    clashes: list[str] = []
    for mirror in MIRRORS:
        site = Path(mirror.site)
        if mirror.site in docs:
            clashes.append(f"{mirror.site} is also a file under docs/")
        if site.stem in ("README", "index") and f"{site.parent}.md" in docs:
            clashes.append(
                f"{mirror.site} would serve the URL {site.parent}/ that "
                f"docs/{site.parent}.md already has"
            )
    assert not clashes, "; ".join(clashes)
