"""
Fetch AI chat templates from the HuggingFace Hub.

The templates themselves are NOT committed: they are model-repo artifacts
under each model's own licence, and they change as vendors revise them.
Committing a snapshot would both take on that licensing question and quietly
freeze the corpus. This script re-fetches them on demand and records a
manifest of sizes and hashes so a run can state exactly which revision it
measured.

Only the HTTP client is needed -- no `transformers`, no `tokenizers`. A chat
template lives at `<repo>/resolve/main/chat_template.jinja` for modern models,
falling back to the `chat_template` field of `tokenizer_config.json` for
older ones.

Usage:
    uv run --no-sync python benchmarks/chat_templates/fetch_templates.py
    uv run --no-sync python benchmarks/chat_templates/fetch_templates.py --add org/model
"""

import argparse
import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATE_DIR = HERE / "templates"
MANIFEST = HERE / "manifest.json"

# The starting corpus. Chosen for variety of template style rather than model
# quality: Qwen and Ornith walk history backwards with reverse slices, GLM and
# Hy4 lean on tojson with keyword arguments, and Hy4 is the largest and most
# branch-heavy template of the four.
DEFAULT_MODELS: tuple[str, ...] = (
    "Qwen/Qwen3.8-Flash-Next",
    "zai-org/GLM-5.3-Flash",
    "tencent/Hy4-preview",
    "ornith-ai/Ornith-1.5-35B-A3B",
)

_UA = {"User-Agent": "hyperdjango-chat-template-benchmark/1.0"}


@dataclass(slots=True)
class TemplateRecord:
    model: str
    filename: str
    source: str  # "chat_template.jinja" | "tokenizer_config.json"
    bytes: int
    sha256: str


def _get(url: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_one(model: str) -> TemplateRecord | None:
    """Fetch one model's chat template, trying both known locations."""
    slug = model.replace("/", "_")
    base = f"https://huggingface.co/{model}/resolve/main"

    text = ""
    source = ""
    try:
        text = _get(f"{base}/chat_template.jinja").decode("utf-8")
        source = "chat_template.jinja"
    except urllib.error.HTTPError:
        # Older repos embed the template in the tokenizer config instead.
        try:
            config = json.loads(_get(f"{base}/tokenizer_config.json").decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as exc:
            print(f"  SKIP {model}: {exc}")
            return None
        raw = config.get("chat_template")
        if isinstance(raw, list):
            # Multi-template repos: a list of {name, template}. "default" is
            # the one apply_chat_template picks when no name is requested.
            chosen = next((t for t in raw if t.get("name") == "default"), raw[0])
            raw = chosen.get("template", "")
        if not raw:
            print(f"  SKIP {model}: no chat_template in tokenizer_config.json")
            return None
        text = raw
        source = "tokenizer_config.json"
    except urllib.error.URLError as exc:
        print(f"  SKIP {model}: {exc}")
        return None

    TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    path = TEMPLATE_DIR / f"{slug}.jinja"
    path.write_text(text, encoding="utf-8")
    record = TemplateRecord(
        model=model,
        filename=path.name,
        source=source,
        bytes=len(text.encode("utf-8")),
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
    print(f"  {model:<40} {record.bytes:>7} B  {source}")
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--add", action="append", default=[], help="extra org/model")
    args = parser.parse_args()

    models = list(DEFAULT_MODELS) + list(args.add)
    print(f"Fetching {len(models)} chat templates -> {TEMPLATE_DIR}")
    records = [r for r in (fetch_one(m) for m in models) if r is not None]

    MANIFEST.write_text(
        json.dumps([asdict(r) for r in records], indent=2) + "\n", encoding="utf-8"
    )
    print(f"\n{len(records)}/{len(models)} fetched; manifest -> {MANIFEST}")
    return 0 if records else 1


if __name__ == "__main__":
    raise SystemExit(main())
