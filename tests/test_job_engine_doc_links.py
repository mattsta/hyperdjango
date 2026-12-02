"""Gate: every link in the job engine's documents reaches what it names.

What was wrong. The engine's reference (``services/pyjobby/docs/``) and the
service README came over from the standalone repository, where the package
sat beside the docs: links such as ``../pyjobby/models.py`` named files that
moved to ``hyperdjango/jobs/`` and no longer exist. Their section links were
written for a GitHub-style slugger that keeps one hyphen per space around an
em dash (``#step--do-not-do-that-twice``); the site's slugger
(python-markdown's ``toc``, which ``mkdocs build`` uses) folds a run of
spaces and hyphens into one, so the site reported a dozen missing anchors and
the links went to the top of the page. ``mkdocs build`` only reports anchors,
and only as notices: a path to a file that does not exist became a link to a
repository URL that answers 404, with no notice at all.

What this holds, for the engine's reference and the service README:

* every relative link names a file or directory that exists in the
  repository, resolved from the document that holds it;
* every ``#fragment`` -- on the same page or on another Markdown file --
  names a heading that file has, slugged as the site slugs it (or the
  explicit ``{ #id }`` the heading declares).

Links inside code fences are not links and are skipped.
"""

from __future__ import annotations

import posixpath
import re
import sys
from pathlib import Path

from markdown.extensions.toc import slugify

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import shipped  # noqa: E402

#: The engine's documents: its reference and the bundled service's README.
DOCUMENTS: tuple[Path, ...] = (
    *shipped(REPO_ROOT / "services" / "pyjobby" / "docs", "*.md"),
    REPO_ROOT / "services" / "pyjobby" / "README.md",
)

_INLINE_LINK = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_REFERENCE_LINK = re.compile(r"^\s*\[[^\]]+\]:\s+(\S+)", re.MULTILINE)
_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*\Z")
_EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|/)", re.IGNORECASE)
#: Inline Markdown the heading's rendered text does not carry.
_INLINE_LINK_TEXT = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_EMPHASIS = re.compile(r"[*`]")
#: An explicit id (``### Title { #the-id }``, the site's attr_list): the
#: heading's id is that, not its slug.
_EXPLICIT_ID = re.compile(r"\s*\{\s*#([\w-]+)\s*\}\s*\Z")


def _unfenced_lines(text: str) -> list[str]:
    lines: list[str] = []
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(line)
    return lines


def _anchors(path: Path) -> frozenset[str]:
    """The ids the site gives ``path``'s headings (duplicates get ``_N``)."""
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    for line in _unfenced_lines(path.read_text(encoding="utf-8")):
        match = _HEADING.match(line)
        if match is None:
            continue
        explicit = _EXPLICIT_ID.search(match.group(2))
        if explicit is not None:
            anchors.add(explicit.group(1))
            continue
        text = _EMPHASIS.sub("", _INLINE_LINK_TEXT.sub(r"\1", match.group(2)))
        slug = slugify(text, "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}_{count}")
    return frozenset(anchors)


def _targets(path: Path) -> list[str]:
    targets: list[str] = []
    for line in _unfenced_lines(path.read_text(encoding="utf-8")):
        # An inline code span is not a link either: `](x)` in prose about links.
        prose = re.sub(r"`[^`]*`", "", line)
        targets.extend(_INLINE_LINK.findall(prose))
        targets.extend(_REFERENCE_LINK.findall(prose))
    return targets


def _broken(document: Path) -> list[str]:
    broken: list[str] = []
    source = document.relative_to(REPO_ROOT).as_posix()
    for target in _targets(document):
        if _EXTERNAL.match(target):
            continue
        path, _, fragment = target.partition("#")
        if path:
            resolved = posixpath.normpath(
                posixpath.join(posixpath.dirname(source), path)
            )
            if resolved.startswith("..") or not (REPO_ROOT / resolved).exists():
                broken.append(f"{source}: {target} — no such file")
                continue
            linked = REPO_ROOT / resolved
        else:
            linked = document
        if fragment and linked.suffix == ".md" and fragment not in _anchors(linked):
            broken.append(
                f"{source}: {target} — {linked.name} has no heading with id "
                f"{fragment!r}"
            )
    return broken


def test_every_engine_doc_link_resolves() -> None:
    broken = [line for document in DOCUMENTS for line in _broken(document)]
    assert not broken, "broken links in the job engine's documents:\n  " + (
        "\n  ".join(broken)
    )


def test_the_slugger_is_the_sites() -> None:
    """The slugs this gate computes are the ones ``mkdocs build`` reports."""
    assert slugify("`step()` — do not do that twice", "-") == (
        "step-do-not-do-that-twice"
    )
    assert slugify("3. Fan-out / fan-in", "-") == "3-fan-out-fan-in"
