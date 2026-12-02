"""
What does formatting a date cost a sitemap page, and does it cost more per thread?

`sitemaps._format_lastmod` runs once per URL and a sitemap page may carry fifty
thousand of them; `syndication._format_rfc3339` runs once per Atom entry. Both
called `datetime.strftime`, which reaches libc's calendar conversion and takes a
process-global mutex there — so the interesting number is not only how long one
call takes but what happens when several workers render feeds at once.

This measures both, in two layers, because they answer different questions:

**The formatter alone.** One date rendered per operation. This is where the
difference lives and where the thread curve shows the lock: a falling curve
means extra workers subtract throughput.

**The whole page.** A realistic sitemap page and a realistic Atom feed, rendered
end to end. The formatter is one of several costs there — XML escaping, f-string
building, list joins — so this is the honest, diluted number a deployment
actually sees, and it is reported next to the undiluted one rather than instead
of it.

Both layers run the same renderer twice, once with the native formatter and once
with the `strftime` expression it replaced, so the only difference between the
arms is the date call.

Gated on `measure_control()`: a throttled or loaded machine cannot demonstrate
parallelism at all, which is indistinguishable from contention in the subject
unless the ceiling is measured alongside.

Usage:
    uv run --no-sync python scripts/bench_sitemap_render.py
    uv run --no-sync python scripts/bench_sitemap_render.py --quick
    uv run --no-sync python scripts/bench_sitemap_render.py --urls 50000
"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)

from hyperdjango import sitemaps as sitemaps_module  # noqa: E402
from hyperdjango import syndication as syndication_module  # noqa: E402
from hyperdjango.sitemaps import Sitemap, _render_sitemap_xml  # noqa: E402
from hyperdjango.syndication import Feed, _render_atom, _render_rss  # noqa: E402

DEFAULT_THREADS = (1, 2, 4, 8, 16, 24)
DEFAULT_URLS = 5_000
DEFAULT_ENTRIES = 200
LOG_DIR = HERE.parent / "logs"

# A spread of offsets, so the measurement is not accidentally taken on the one
# offset shape (`+0000`) that is cheapest to render.
OFFSETS = (
    timedelta(0),
    timedelta(hours=5, minutes=30),
    timedelta(hours=-8),
    timedelta(hours=5, minutes=45),
)


# ── The formatters as they were, kept here so the A/B is a real A/B ─────────


def python_format_lastmod(dt: datetime) -> str:
    """The cheapest pure-Python renderer that stays inside the W3C profile.

    Not the `strftime("%z")` this once called: that wrote the colonless
    `+0000`, outside the grammar a sitemap is parsed with, so timing against it
    would be timing against a renderer we would not ship. This is the correct
    Python, so the A/B measures the native win and not the difference between
    a right answer and a wrong one.
    """
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.isoformat(timespec="seconds")
    return dt.isoformat()


def python_format_rfc3339(dt: datetime) -> str:
    """`syndication._format_rfc3339` before the native call replaced it."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_RFC822_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RFC822_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)  # fmt: skip


def python_format_rfc822(dt: datetime) -> str:
    """`syndication._format_rfc822` before the native call replaced it."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    utc = dt.astimezone(UTC)
    return (
        f"{_RFC822_DAYS[utc.weekday()]}, "
        f"{utc.day:02d} {_RFC822_MONTHS[utc.month - 1]} {utc.year} "
        f"{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d} +0000"
    )


# ── The documents being rendered ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Doc:
    """One item in a sitemap or a feed."""

    index: int
    updated: datetime

    def get_absolute_url(self) -> str:
        return f"/articles/{self.index}/the-title-of-article-{self.index}"


def build_docs(count: int, salt: int) -> list[Doc]:
    """A private list of items for one thread.

    `salt` shifts the instants so two threads never share a datetime object —
    and, less obviously, every thread gets its OWN `timezone` instances rather
    than the module-level singletons. A shared `tzinfo` is a contended
    reference count on every `utcoffset()` call, which on a free-threaded build
    swamps the thing being measured: with the singletons in place the native
    formatter's curve fell to 0.6x on twenty-four threads, all of it the
    harness's own sharing.
    """
    base = datetime(2026, 3, 23, 14, 30, 45, 123_456)
    zones = tuple(timezone(offset) for offset in OFFSETS)
    return [
        Doc(
            index=i,
            updated=(base + timedelta(seconds=i * 37 + salt)).replace(
                tzinfo=zones[(i + salt) % len(zones)]
            ),
        )
        for i in range(count)
    ]


class DocSitemap(Sitemap):
    """A sitemap over a fixed list of items, with a lastmod on every one."""

    changefreq = "daily"
    priority = 0.8

    def __init__(self, docs: list[Doc]) -> None:
        self.docs = docs

    def items(self) -> list[Any]:
        return self.docs

    def lastmod(self, item: Any) -> datetime:
        return item.updated


@dataclass
class DocFeed(Feed):
    """A feed over a fixed list of items, with a pubdate on every one."""

    docs: list[Doc] = field(default_factory=list)

    def title(self) -> str:
        return "Benchmark feed"

    def link(self) -> str:
        return "https://example.com/"

    def description(self) -> str:
        return "Every entry carries a pubdate, which is the point."

    def items(self) -> list[Any]:
        return self.docs

    def item_title(self, item: Any) -> str:
        return f"Article {item.index}"

    def item_link(self, item: Any) -> str:
        return item.get_absolute_url()

    def item_description(self, item: Any) -> str:
        return f"The body of article {item.index}."

    def item_pubdate(self, item: Any) -> datetime:
        return item.updated


# ── The workloads ───────────────────────────────────────────────────────────


def formatter_work(fn: Callable[[datetime], str], salt: int) -> Callable[[int], None]:
    """One date rendered per operation, off a per-thread list."""
    moments = [doc.updated for doc in build_docs(64, salt)]
    span = len(moments)

    def work(i: int) -> None:
        fn(moments[i % span])

    return work


def sitemap_work(urls: int, salt: int) -> Callable[[int], None]:
    """One whole sitemap page rendered per operation."""
    sitemap = DocSitemap(build_docs(urls, salt))
    render = _render_sitemap_xml
    host = f"example{salt}.com"

    def work(_i: int) -> None:
        render(sitemap, 1, host)

    return work


def feed_work(entries: int, salt: int, atom: bool) -> Callable[[int], None]:
    """One whole feed rendered per operation."""
    feed = DocFeed(docs=build_docs(entries, salt))
    render = _render_atom if atom else _render_rss

    def work(_i: int) -> None:
        render(feed, None)

    return work


# ── Reporting ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Arm:
    """One measured curve, with the unit its operations are counted in."""

    name: str
    unit: str
    per_op: int
    result: ScalingResult

    @property
    def us_per_op(self) -> float:
        base = self.result.baseline
        return 1e6 / base if base > 0 else 0.0

    @property
    def ns_per_item(self) -> float:
        base = self.result.baseline
        return 1e9 / (base * self.per_op) if base > 0 else 0.0


@dataclass(slots=True)
class Report:
    """Everything one invocation measured."""

    threads: tuple[int, ...]
    seconds: float
    urls: int
    entries: int
    control: ScalingResult
    arms: list[Arm] = field(default_factory=list)

    def table(self) -> str:
        head = ["arm", "us/op", "ns/item", *[f"{n}t" for n in self.threads], "best"]
        rows = [head, ["---"] * len(head)]
        for arm in self.arms:
            cells = [arm.name, f"{arm.us_per_op:.2f}", f"{arm.ns_per_item:.0f}"]
            for n in self.threads:
                cells.append(f"{arm.result.speedup_at(n):.2f}x")
            cells.append(f"{arm.result.best_speedup:.2f}x")
            rows.append(cells)
        control = ["control (pure arithmetic)", "-", "-"]
        for n in self.threads:
            control.append(f"{self.control.speedup_at(n):.2f}x")
        control.append(f"{self.control.best_speedup:.2f}x")
        rows.append(control)
        return "\n".join("| " + " | ".join(r) + " |" for r in rows)

    def pairs(self) -> list[tuple[str, Arm, Arm]]:
        """Each native arm beside the python arm of the same name."""
        by_name = {arm.name: arm for arm in self.arms}
        out: list[tuple[str, Arm, Arm]] = []
        for name, arm in by_name.items():
            if not name.endswith(" native"):
                continue
            other = by_name.get(name[: -len(" native")] + " python")
            if other is not None:
                out.append((name[: -len(" native")], arm, other))
        return out

    def to_json(self) -> dict[str, object]:
        return {
            "threads": list(self.threads),
            "seconds": self.seconds,
            "urls": self.urls,
            "entries": self.entries,
            "control_best": self.control.best_speedup,
            "arms": [
                {
                    "name": arm.name,
                    "unit": arm.unit,
                    "per_op": arm.per_op,
                    "us_per_op": arm.us_per_op,
                    "ns_per_item": arm.ns_per_item,
                    "points": [
                        {"threads": p.threads, "ops_per_sec": p.ops_per_sec}
                        for p in arm.result.points
                    ],
                }
                for arm in self.arms
            ],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threads", default=",".join(str(n) for n in DEFAULT_THREADS))
    parser.add_argument("--seconds", type=float, default=1.8)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--urls", type=int, default=DEFAULT_URLS)
    parser.add_argument("--entries", type=int, default=DEFAULT_ENTRIES)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()

    threads = tuple(int(n) for n in args.threads.split(","))
    seconds = args.seconds
    repeats = args.repeats
    if args.quick:
        threads = (1, 4)
        seconds = 0.4
        repeats = 1

    native_lastmod = sitemaps_module._format_lastmod
    native_rfc3339 = syndication_module._format_rfc3339
    native_rfc822 = syndication_module._format_rfc822

    print(f"threads={threads} seconds={seconds} repeats={repeats}")
    print(f"urls/page={args.urls} entries/feed={args.entries}\n")

    control = measure_control(threads=threads, seconds=seconds)
    report = Report(
        threads=threads,
        seconds=seconds,
        urls=args.urls,
        entries=args.entries,
        control=control,
    )

    def add(name: str, unit: str, per_op: int, make_work) -> None:
        print(f"  measuring {name} ...", flush=True)
        report.arms.append(
            Arm(
                name=name,
                unit=unit,
                per_op=per_op,
                result=measure_scaling(
                    make_work,
                    threads=threads,
                    seconds=seconds,
                    label=name,
                    repeats=repeats,
                ),
            )
        )

    # Layer one: the formatter on its own.
    add("lastmod native", "date", 1, lambda i: formatter_work(native_lastmod, i))
    add("lastmod python", "date", 1, lambda i: formatter_work(python_format_lastmod, i))
    add("rfc3339 native", "date", 1, lambda i: formatter_work(native_rfc3339, i))
    add("rfc3339 python", "date", 1, lambda i: formatter_work(python_format_rfc3339, i))
    add("rfc822 native", "date", 1, lambda i: formatter_work(native_rfc822, i))
    add("rfc822 python", "date", 1, lambda i: formatter_work(python_format_rfc822, i))

    # Layer two: whole documents. The module global is swapped for the python
    # arm so the renderer is identical and only the date call differs.
    add("sitemap page native", "url", args.urls, lambda i: sitemap_work(args.urls, i))
    sitemaps_module._format_lastmod = python_format_lastmod
    try:
        add(
            "sitemap page python",
            "url",
            args.urls,
            lambda i: sitemap_work(args.urls, i),
        )
    finally:
        sitemaps_module._format_lastmod = native_lastmod

    add(
        "atom feed native",
        "entry",
        args.entries,
        lambda i: feed_work(args.entries, i, True),
    )
    add(
        "rss feed native",
        "entry",
        args.entries,
        lambda i: feed_work(args.entries, i, False),
    )
    syndication_module._format_rfc3339 = python_format_rfc3339
    syndication_module._format_rfc822 = python_format_rfc822
    try:
        add(
            "atom feed python",
            "entry",
            args.entries,
            lambda i: feed_work(args.entries, i, True),
        )
        add(
            "rss feed python",
            "entry",
            args.entries,
            lambda i: feed_work(args.entries, i, False),
        )
    finally:
        syndication_module._format_rfc3339 = native_rfc3339
        syndication_module._format_rfc822 = native_rfc822

    print("\n" + report.table())
    print()
    for label, native, python in report.pairs():
        ratio = python.us_per_op / native.us_per_op if native.us_per_op else 0.0
        print(
            f"{label}: {python.us_per_op:.2f} -> {native.us_per_op:.2f} us/op "
            f"({ratio:.2f}x), scaling {python.result.best_speedup:.2f}x -> "
            f"{native.result.best_speedup:.2f}x"
        )

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    json_path = LOG_DIR / "bench_sitemap_render.json"
    md_path = LOG_DIR / "bench_sitemap_render.md"
    json_path.write_text(json.dumps(report.to_json(), indent=2))
    md_path.write_text(report.table() + "\n")
    print(f"\n-> {md_path}\n-> {json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
