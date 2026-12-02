"""
One interpreter rendering one template for a fixed window, printing the count.

Used by `bench_render_processes.py` as the process-mode worker, and importable
by it for the thread-mode path so both modes render exactly the same thing.
Run it directly to sanity-check a single worker's rate.
"""

import argparse
import time
from pathlib import Path

from hyperdjango._hyperdjango_native import _template_compile, _template_render

from hyperdjango.templating import TemplateEngine

CORPUS = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "chat_templates"
    / "templates_top"
)

MESSAGES = (
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": "Hello there, how are you today?"},
    {"role": "assistant", "content": "I am well, thank you for asking."},
    {"role": "user", "content": "Can you explain templates?"},
)


def load_source(template: str) -> str:
    return (CORPUS / f"{template}.jinja").read_text(encoding="utf-8")


def build_context(base: dict) -> dict:
    """A context whose every leaf is this worker's own.

    Strings are rebuilt rather than referenced: sharing them between threads
    would put a contended reference count on every variable read, which is the
    fixture contending rather than the engine.
    """
    ctx = dict(base)
    ctx.update(
        {
            "messages": [
                {"".join([k]): "".join([v]) for k, v in m.items()} for m in MESSAGES
            ],
            "tools": None,
            "add_generation_prompt": True,
            "bos_token": "".join(["<s>"]),
            "eos_token": "".join(["</s>"]),
        }
    )
    return ctx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--template", default="Qwen_Qwen3-4B-Instruct-2507")
    args = parser.parse_args()

    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    engine.render_string("warm", {})
    ctx = build_context(dict(engine._globals))
    capsule = _template_compile(load_source(args.template), "<worker>")
    _template_render(capsule, ctx)

    deadline = time.monotonic() + args.seconds
    renders = 0
    while time.monotonic() < deadline:
        for _ in range(50):
            _template_render(capsule, ctx)
        renders += 50
    print(renders)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
