"""mkdocs hook: publish the documentation that lives beside its code.

The job engine's reference lives in ``services/pyjobby/docs/`` (its tests read
those files, so they stay there) and HyperPager's reference and operations
guide in ``services/hyperpager/``. mkdocs only builds pages under ``docs/``,
so without this the site's job and HyperPager pages linked to files the site
does not have.

``MIRRORS`` names each source file and the site path it is published at. On
``on_files`` every mirror is added to the build as a generated page whose
content is the source file with its relative links rewritten for the page's
site location:

* a link to another mirrored file points at that file's mirror;
* a link to a file under ``docs/`` points at that page;
* any other link inside the repository (a module, an example directory, a
  rules file) points at the file on the repository host, since the site does
  not carry it.

The source file stays the one copy: nothing is written to ``docs/``, and an
edit to the source is on the site at the next build.
``tests/test_site_nav_reaches_every_page.py`` holds that every engine and
HyperPager doc is mirrored and that every mirror is in the nav.

Wired in ``mkdocs.yml`` as ``hooks: [scripts/mkdocs_service_docs.py]``.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.files import File, Files

REPO_ROOT = Path(__file__).resolve().parents[1]
#: The branch repository links point at (the one ``edit_uri`` names).
REPO_BRANCH = "main"


@dataclass(frozen=True, slots=True)
class Mirror:
    """One source file published on the site."""

    #: Repository-relative path of the source file.
    source: str
    #: Path under ``docs/`` the page is published at.
    site: str


#: Every published source file. A link between mirrored files is rewritten
#: to the target's site path, so a mirror may be renamed: the two README.md
#: files are, because ``jobs/README.md`` would take the URL ``jobs/`` that
#: ``docs/jobs.md`` already has (and ``hyperpager/`` likewise).
MIRRORS: tuple[Mirror, ...] = (
    Mirror("services/pyjobby/docs/README.md", "jobs/reference.md"),
    *(
        Mirror(f"services/pyjobby/docs/{name}", f"jobs/{name}")
        for name in (
            "ARCHITECTURE.md",
            "deployment-guide.md",
            "writing-jobs.md",
            "CLIENT_LIBRARY.md",
            "EXAMPLES.md",
            "DXE.md",
            "DAGS.md",
            "ASSETS.md",
            "COMING_FROM_AIRFLOW.md",
            "COMING_FROM_DAGSTER.md",
            "STATECHARTS.md",
            "RECURRING_SCHEDULER.md",
            "SCALE.md",
            "OPERATIONS.md",
            "ADMIN_TOOLS.md",
            "TROUBLESHOOTING.md",
            "WEBSOCKET_DASHBOARD.md",
            "TESTING.md",
        )
    ),
    Mirror("services/hyperpager/README.md", "hyperpager/reference.md"),
    Mirror("services/hyperpager/OPERATIONS.md", "hyperpager/operations.md"),
)

# An inline link or image target: ](target) or ](target "title").
_INLINE_LINK = re.compile(r"(\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
# A reference definition: [label]: target
_REFERENCE_LINK = re.compile(r"^(\s*\[[^\]]+\]:\s+)(\S+)", re.MULTILINE)
_FENCE = re.compile(r"^\s*(```|~~~)")
_EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|#|/)", re.IGNORECASE)


def _repo_url(config: MkDocsConfig, path: str) -> str:
    kind = "tree" if (REPO_ROOT / path).is_dir() else "blob"
    return f"{config.repo_url.rstrip('/')}/{kind}/{REPO_BRANCH}/{path}"


def rewrite_target(target: str, mirror: Mirror, config: MkDocsConfig) -> str:
    """Where ``target``, written relative to ``mirror.source``, points on the site."""
    if _EXTERNAL.match(target):
        return target
    path, _, fragment = target.partition("#")
    anchor = f"#{fragment}" if fragment else ""
    resolved = posixpath.normpath(
        posixpath.join(posixpath.dirname(mirror.source), path)
    )
    page_dir = posixpath.dirname(mirror.site) or "."
    for other in MIRRORS:
        if other.source == resolved:
            return posixpath.relpath(other.site, page_dir) + anchor
    if resolved.startswith("docs/") and (REPO_ROOT / resolved).is_file():
        return posixpath.relpath(resolved[len("docs/") :], page_dir) + anchor
    return _repo_url(config, resolved.rstrip("/")) + anchor


def rewrite_links(text: str, mirror: Mirror, config: MkDocsConfig) -> str:
    """``text`` with every relative link outside a code fence rewritten."""
    out: list[str] = []
    fenced = False
    for line in text.splitlines(keepends=True):
        if _FENCE.match(line):
            fenced = not fenced
            out.append(line)
            continue
        if fenced:
            out.append(line)
            continue
        line = _INLINE_LINK.sub(
            lambda m: (
                m.group(1) + rewrite_target(m.group(2), mirror, config) + m.group(3)
            ),
            line,
        )
        line = _REFERENCE_LINK.sub(
            lambda m: m.group(1) + rewrite_target(m.group(2), mirror, config), line
        )
        out.append(line)
    return "".join(out)


def on_config(config: MkDocsConfig) -> MkDocsConfig:
    """``mkdocs serve`` rebuilds when a mirrored source file changes."""
    for directory in sorted({str((REPO_ROOT / m.source).parent) for m in MIRRORS}):
        if directory not in config.watch:
            config.watch.append(directory)
    return config


def on_files(files: Files, config: MkDocsConfig) -> Files:
    """Add every mirror to the build as a generated page."""
    for mirror in MIRRORS:
        source = REPO_ROOT / mirror.source
        content = rewrite_links(source.read_text(encoding="utf-8"), mirror, config)
        page = File.generated(config, mirror.site, content=content)
        # The edit button opens the source file: edit_uri is joined to the
        # config's ``edit/<branch>/docs/``, so step out of docs/ first.
        page.edit_uri = f"../{mirror.source}"
        files.append(page)
    return files
