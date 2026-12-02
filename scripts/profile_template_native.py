"""
Render one template in a tight loop, so a sampling profiler can be attached.

Every other tool here measures a construct from the outside — how long it took,
how many times it allocated — which says WHAT is slow and never WHERE. Closing
a gap by reasoning about which C call must be expensive is guesswork, and it
produced three changes in a row that measured as noise.

This exists to be sampled. It prints its own PID and then renders until told to
stop, so a profiler can attach and report the actual stacks:

    uv run --no-sync python scripts/profile_template_native.py --source-name if_taken &
    sample <pid> 5 -file logs/sample_if_taken.txt

`sample` is on every macOS box and needs no build flags. The equivalent
elsewhere is `perf record -p <pid>`.

The loop is deliberately minimal — one compiled template, one context, one
native call — so the samples describe the render path and not the harness.
"""

import argparse
import os
import sys
import threading
import time
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _pin_object,
    _template_alias,
    _template_compile,
    _template_render,
)

from hyperdjango.templating import TemplateEngine

CORPUS = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "chat_templates"
    / "templates_top"
)

# The constructs the ranked gap list cares about, each isolated so its samples
# are not mixed with anything else's.
SOURCES: dict[str, str] = {
    "if_taken": "{% if n %}y{% endif %}",
    "if_not_taken": "{% if not n %}y{% endif %}",
    "comparison": "{% if n > 1 %}y{% endif %}",
    "length": "{{ items | length }}",
    "simple_var": "{{ s }}",
    "dict_subscript": "{{ d['role'] }}",
    "plus_concat": "{{ 'a' + s }}",
    "inline_ternary": "{{ 'a' if n else 'b' }}",
    "for_ints": "{% for i in items %}{{ i }}{% endfor %}",
    "static_text": "abcdefghij",
    # The one construct the scaling matrix found that gets SLOWER as threads
    # are added. Both numeric spellings, because a float and an int reach
    # different code inside CPython's round.
    "round_float": "{{ f | round(2) }}",
    "round_int": "{{ n | round }}",
}

CTX: dict[str, object] = {
    "s": "hello world",
    "n": 42,
    "f": 12.3456,
    "d": {"role": "user", "content": "text"},
    "items": list(range(8)),
    "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
}


def _private_copy(value):
    """Copy a context so no leaf object is shared between threads.

    `copy.deepcopy` treats strings as atomic, so a "deep" copy still hands
    every thread the SAME strings — and reading one touches a reference count
    every core is writing to. Strings are rebuilt through a join to get a
    distinct object of equal value; small integers are immortal and cost
    nothing to share.
    """
    if isinstance(value, str):
        return "".join([value])
    if isinstance(value, dict):
        return {_private_copy(k): _private_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_private_copy(v) for v in value]
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-name",
        default="if_taken",
        help="a name from SOURCES, or 'corpus' for a real chat "
        "template — production renders those, not isolated "
        "constructs, and their profile is a different shape",
    )
    parser.add_argument(
        "--corpus-template",
        default="Qwen_Qwen3-4B-Instruct-2507",
        help="which corpus template, without the .jinja suffix",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=100,
        help="occurrences of the construct inside the template, so "
        "the construct rather than the per-render fixed cost "
        "dominates the samples. Ignored for --source-name corpus",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=1,
        help="render on this many threads. Comparing a 1-thread "
        "profile with an 8-thread one is how contention "
        "becomes visible: a frame that grows with thread "
        "count is shared, and nothing else is",
    )
    parser.add_argument("--seconds", type=float, default=20.0)
    args = parser.parse_args()

    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    engine.render_string("warm", {})
    ctx = dict(engine._globals)
    ctx.update(CTX)

    if args.source_name == "corpus":
        path = CORPUS / f"{args.corpus_template}.jinja"
        if not path.is_file():
            print(f"no such corpus template: {path}")
            return 1
        source = path.read_text(encoding="utf-8")
        ctx.update(
            {
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "Hello there, how are you today?"},
                    {
                        "role": "assistant",
                        "content": "I am well, thank you for asking.",
                    },
                    {"role": "user", "content": "Can you explain templates?"},
                ],
                "tools": None,
                "add_generation_prompt": True,
                "bos_token": "<s>",
                "eos_token": "</s>",
            }
        )
        label = f"corpus_{args.corpus_template}"
    else:
        source = SOURCES[args.source_name] * args.repeat
        label = args.source_name

    owner = _template_compile(source, "<profile>")
    _pin_object(owner)
    _template_render(owner, ctx)

    print(f"pid {os.getpid()}  source={label}  threads={args.threads}")
    print(f"sample {os.getpid()} 6 -file logs/sample_{label}_{args.threads}t.txt")
    sys.stdout.flush()

    deadline = time.monotonic() + args.seconds
    counts = [0] * args.threads

    def worker(index: int) -> None:
        # A private handle and a private context, exactly as the engine hands
        # them out. Sharing either would profile the sharing rather than the
        # render.
        handle = _template_alias(owner)
        # Deep-private, not `dict(ctx)`. A shallow copy shares every string and
        # message dict between threads, so each render decrements reference
        # counts other cores are also writing — the profile fills with
        # `_Py_DecRefShared` and describes the fixture instead of the engine.
        local_ctx = _private_copy(ctx)
        render = _template_render
        n = 0
        while time.monotonic() < deadline:
            for _ in range(50):
                render(handle, local_ctx)
            n += 50
        counts[index] = n

    workers = [threading.Thread(target=worker, args=(i,)) for i in range(args.threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    print(f"{sum(counts)} renders across {args.threads} thread(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
