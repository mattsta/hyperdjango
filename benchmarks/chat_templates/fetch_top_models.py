"""
Expand the corpus by drawing chat templates from several Hub rankings.

Four hand-picked templates found nine distinct gaps. A hundred found more, and
more importantly found the LONG TAIL -- the one template in eighty that uses a
construct nobody else does. That tail is the difference between "renders the
popular models" and "renders anything".

Downloads is the obvious ranking, and it was the only one until it ran out: the
Hub refuses to page past ~3000 models, so the most-downloaded axis simply STOPS
having anything new to offer. Depth is finite; axes are not. Likes, trending
and last-modified rank the same population differently, and
`image-text-to-text` is a different population — multimodal templates take
content as a list of typed parts, a shape the text-only ranking barely
contains.

Models without a chat template are skipped (base models, encoders); models
whose template is byte-identical to one already fetched are deduplicated, since
a hundred forks of the same Qwen template exercise the same code path a hundred
times. Both counts are reported rather than silently absorbed.

Usage:
    uv run --no-sync python benchmarks/chat_templates/fetch_top_models.py --limit 100
    uv run --no-sync python benchmarks/chat_templates/fetch_top_models.py --limit 460 --skip 1540

Then measure the corpus:
    uv run --no-sync python benchmarks/chat_templates/probe_compat.py --dir benchmarks/chat_templates/templates_top
"""

import argparse
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
_UA = {"User-Agent": "hyperdjango-chat-template-benchmark/1.0"}
_API = "https://huggingface.co/api/models"


@dataclass(slots=True)
class CorpusEntry:
    model: str
    filename: str
    downloads: int
    bytes: int
    sha256: str


def _get(url: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


# The Hub caps a single listing page well below the few hundred models a
# corpus of this size needs to consider, so a ranking is walked a page at a
# time. One un-paginated request was the reason the corpus stopped at 84.
_PAGE = 100

# The Hub REFUSES `skip` beyond this with HTTP 400. That is a hard ceiling on
# what any single ranking can show: the top ~3000 of it and nothing further, no
# matter how patiently it is paged. Walking further down the downloads ranking
# stopped being possible at 340 templates, which is why the corpus grows by
# adding AXES rather than by adding depth.
_SKIP_CEILING = 3000


@dataclass(frozen=True, slots=True)
class Axis:
    """One ordering of one slice of the Hub, walked to the skip ceiling."""

    pipeline_tag: str
    sort: str

    @property
    def label(self) -> str:
        return f"{self.pipeline_tag}/{self.sort}"


# Each axis surfaces a DIFFERENT population, and the differences are the point:
#
#   downloads      what serves the most traffic — the original axis
#   likes          what people endorse, which over-weights small and new models
#   trendingScore  what is being adopted right now, ahead of its download count
#   lastModified   what was touched most recently, where a template is most
#                  likely to use a construct the older ones predate
#
# and beyond text-generation, `image-text-to-text` is where multimodal chat
# templates live — content as a LIST of typed parts rather than a string, a
# whole template shape the text-only ranking barely contains.
_AXES: tuple[Axis, ...] = (
    Axis("text-generation", "downloads"),
    Axis("text-generation", "likes"),
    Axis("text-generation", "trendingScore"),
    Axis("text-generation", "lastModified"),
    Axis("image-text-to-text", "downloads"),
    Axis("image-text-to-text", "likes"),
    Axis("text2text-generation", "downloads"),
)


def list_axis(axis: Axis, wanted: int, skip: int = 0) -> list[tuple[str, int]]:
    """Model ids along one axis, best-first, stopping at the Hub's ceiling."""
    collected: list[tuple[str, int]] = []
    offset = skip
    while len(collected) < wanted and offset < _SKIP_CEILING:
        query = urllib.parse.urlencode(
            {
                "pipeline_tag": axis.pipeline_tag,
                "sort": axis.sort,
                "direction": "-1",
                "limit": _PAGE,
                "skip": offset,
            }
        )
        try:
            payload = json.loads(_get(f"{_API}?{query}").decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # One axis refusing is not the run failing: the others still have
            # models to offer, and a corpus built from six axes instead of
            # seven is worth more than no corpus at all.
            print(f"  {axis.label}: listing stopped at skip={offset} ({exc})")
            break
        if not payload:
            break  # this ranking is exhausted
        collected.extend((m["id"], int(m.get("downloads", 0))) for m in payload)
        offset += _PAGE
    return collected


def list_top_models(limit: int, skip: int = 0) -> list[tuple[str, int]]:
    """Candidate model ids, drawn from every axis and deduplicated.

    Over-fetches by a wide margin because a large share of models are base
    models with no chat template at all, and that is only detectable by asking
    for the template.

    `skip` walks further down EVERY axis, which is what makes "the ones the
    last run did not reach" reachable — up to the Hub's ceiling, after which
    only a new axis adds anything.
    """
    wanted_per_axis = limit * 4
    collected: list[tuple[str, int]] = []
    seen: set[str] = set()
    for axis in _AXES:
        found = list_axis(axis, wanted_per_axis, skip)
        fresh = [(model, dl) for model, dl in found if model not in seen]
        seen.update(model for model, _ in fresh)
        collected.extend(fresh)
        print(
            f"  {axis.label}: {len(found)} listed, {len(fresh)} not seen on "
            f"an earlier axis"
        )
    return collected


def fetch_template(model: str) -> str:
    """Return the chat template source, or "" if the model has none."""
    base = f"https://huggingface.co/{model}/resolve/main"
    try:
        return _get(f"{base}/chat_template.jinja").decode("utf-8")
    except urllib.error.HTTPError, urllib.error.URLError, UnicodeDecodeError:
        pass
    try:
        config = json.loads(_get(f"{base}/tokenizer_config.json").decode("utf-8"))
    except urllib.error.HTTPError, urllib.error.URLError, ValueError:
        return ""
    raw = config.get("chat_template")
    if isinstance(raw, list):
        chosen = next((t for t in raw if t.get("name") == "default"), raw[0])
        raw = chosen.get("template", "")
    return raw if isinstance(raw, str) else ""


def load_manifest(path: Path) -> list[CorpusEntry]:
    """What a previous run already collected, or nothing."""
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    return [CorpusEntry(**item) for item in raw]


@dataclass(frozen=True, slots=True)
class Fetched:
    """One model's template, or the reason there is none."""

    model: str
    downloads: int
    source: str


def fetch_all(candidates: list[tuple[str, int]], workers: int) -> list[Fetched]:
    """Every candidate's template, fetched concurrently, in ranking order.

    The cost here is entirely network round-trips — two per model that has no
    `chat_template.jinja`, since the tokenizer config is tried next. Serially
    that is minutes of waiting for a few hundred models and nothing else, which
    is why the corpus was last expanded by hand.

    Order is restored afterwards so the corpus is the top N by downloads
    regardless of which request happened to return first.
    """
    results: dict[str, Fetched] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(fetch_template, model): (model, downloads)
            for model, downloads in candidates
        }
        for future in as_completed(futures):
            model, downloads = futures[future]
            try:
                source = future.result()
            except Exception:  # noqa: BLE001 - a failed fetch is "no template"
                source = ""
            results[model] = Fetched(model, downloads, source)
    return [results[model] for model, _ in candidates if model in results]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit", type=int, default=100, help="templates the corpus should end up with"
    )
    parser.add_argument("--out", default="templates_top", help="output dir")
    parser.add_argument(
        "--skip",
        type=int,
        default=0,
        help="start this far down the download ranking, to reach "
        "models an earlier run already walked past",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="ignore what is already fetched and rebuild the corpus from scratch",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=16,
        help="concurrent fetches; the work is network round "
        "trips, so this is the whole runtime",
    )
    args = parser.parse_args()

    out_dir = HERE / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = HERE / f"{args.out}_manifest.json"

    # Incremental by default: keep what is there, add what is new. Re-fetching
    # a corpus to add to it wastes the network and, worse, can silently drop a
    # template whose model has since been removed from the Hub.
    existing = [] if args.fresh else load_manifest(manifest_path)
    entries: list[CorpusEntry] = list(existing)
    seen_hashes: dict[str, str] = {e.sha256: e.model for e in existing}
    seen_models = {e.model for e in existing}
    if existing:
        print(
            f"Resuming: {len(existing)} templates already collected "
            f"(--fresh to start over)"
        )

    want = args.limit
    print(
        f"Ranking text models by downloads "
        f"(target {want} templates, skipping {args.skip})"
    )
    try:
        candidates = list_top_models(want, args.skip)
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        print(f"Hub listing failed: {exc}")
        return 1

    pending = [(m, d) for m, d in candidates if m not in seen_models]
    print(
        f"{len(candidates)} candidates, {len(pending)} not already collected; "
        f"fetching with {args.workers} workers"
    )

    skipped_no_template = 0
    duplicates: list[tuple[str, str]] = []

    for got in fetch_all(pending, args.workers):
        if len(entries) >= want:
            break
        if not got.source.strip():
            skipped_no_template += 1
            continue
        digest = hashlib.sha256(got.source.encode("utf-8")).hexdigest()
        if digest in seen_hashes:
            # A fork with an identical template exercises no new code path.
            # Recorded WITH the model it duplicates, so the corpus can say what
            # it chose not to keep rather than only how many.
            duplicates.append((got.model, seen_hashes[digest]))
            continue
        seen_hashes[digest] = got.model

        slug = got.model.replace("/", "_")
        path = out_dir / f"{slug}.jinja"
        path.write_text(got.source, encoding="utf-8")
        entries.append(
            CorpusEntry(
                model=got.model,
                filename=path.name,
                downloads=got.downloads,
                bytes=len(got.source.encode("utf-8")),
                sha256=digest,
            )
        )
        print(f"  [{len(entries):>3}] {got.model:<52} {len(got.source):>7} B")

    manifest_path.write_text(
        json.dumps([asdict(e) for e in entries], indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"\n{len(entries)} unique templates -> {out_dir} "
        f"({len(entries) - len(existing)} new)\n"
        f"  skipped: {skipped_no_template} with no chat template, "
        f"{len(duplicates)} byte-identical duplicates\n"
        f"  manifest -> {manifest_path}"
    )
    for model, original in duplicates[:8]:
        print(f"    duplicate: {model} == {original}")
    return 0 if entries else 1


if __name__ == "__main__":
    raise SystemExit(main())
