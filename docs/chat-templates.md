# Chat Templates

Rendering a model's chat template is on the hot path of every LLM request. It
runs before the tokenizer, once per request, and under `transformers` it runs
through Jinja2 — a Python-VM template engine doing string work in a language
that is not fast at string work.

HyperDjango's template engine is a compiled, native implementation of the same
language. It is a drop-in for this job: same syntax, same filters, same
sandbox, same refusals. Across the 583 chat templates real models ship, on
eight input shapes, it renders **4.90× faster at the median** and is faster on
**99.0% of measured pairs** — while producing byte-identical output, which is
the only reason the speed means anything.

|                                  |     HyperDjango |    Jinja2 |           |
| -------------------------------- | --------------: | --------: | --------: |
| Render, single turn              |         3.21 µs |   19.1 µs | **6.39×** |
| Compile a cold template          |        18,044/s |     120/s |  **159×** |
| Hot path, one process, 8 threads | **5,810,639/s** | 251,693/s | **23.1×** |
| 8 worker processes               |     1,651,030/s | 194,939/s |  **8.5×** |

- [Why this is worth doing](#why-this-is-worth-doing)
- [Quick start](#quick-start)
- [Matching the transformers environment](#matching-the-transformers-environment)
- [Compatibility, and how it is verified](#compatibility-and-how-it-is-verified)
- [Performance](#performance)
- [Concurrency](#concurrency)
- [Running the benchmark yourself](#running-the-benchmark-yourself)

For general web templating — inheritance, macros, autoescape, custom filters —
see [templates-guide.md](templates-guide.md) and [templates.md](templates.md).

---

## Why this is worth doing

A chat template is not a small template. A 129-message conversation renders
through a loop with per-message branching on role, tool calls, reasoning
traces, and content that may be a string or a list of typed parts. Model
authors write them defensively, so they are full of `{% if %}` chains that run
per message.

Under Jinja2 that costs 810 µs at the median for a long conversation. Per
request, before the model does anything. At a thousand requests a second that
is most of a core spent formatting text.

The same template renders in 159 µs here — one core serves 6,273 of those a
second instead of 1,235, and eight threads in one process serve 17,156.

---

## Quick start

```python
from hyperdjango.templating import TemplateEngine

engine = TemplateEngine(
    autoescape=False,  # chat templates emit raw control tokens
    trim_blocks=True,
    lstrip_blocks=True,
    sandboxed=True,
)

prompt = engine.render_string(
    template_source,
    {
        "messages": messages,
        "tools": tools,
        "add_generation_prompt": True,
        "bos_token": tokenizer.bos_token,
        "eos_token": tokenizer.eos_token,
    },
)
```

`autoescape=False` is not optional. Chat templates emit raw control tokens like
`<|im_start|>`, and HTML-escaping them corrupts every prompt.

Compiled templates are cached, so the cost above is a render, not a compile.
The first render of a given source compiles it; subsequent renders reuse the
compiled form.

---

## Matching the transformers environment

`transformers` does three things to a stock Jinja2 environment before it
renders a chat template. An engine missing any of them produces different
bytes for reasons that have nothing to do with the engine:

| What                            | Why it matters                                                                                                        |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `trim_blocks` + `lstrip_blocks` | Whitespace around block tags. Without these, every prompt carries extra newlines.                                     |
| `raise_exception(msg)`          | Templates call it to **reject** malformed input. Without it, a template that should refuse renders something instead. |
| `strftime_now(fmt)`             | Current date. Templates put it in the system prompt; without it that line is blank.                                   |

The first is a constructor argument. The other two are globals:

```python
from datetime import datetime
from hyperdjango.templating import TemplateEngine, strftime_now


class TemplateRejected(RuntimeError):
    """A template refusing its input — a legitimate outcome, not a failure."""


engine = TemplateEngine(
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
    sandboxed=True,
)
engine.add_global("raise_exception", _raise)
engine.add_global("strftime_now", strftime_now)


def _raise(message: str = "") -> str:
    raise TemplateRejected(message)
```

`sandboxed=True` matches `ImmutableSandboxedEnvironment`, which is what
`transformers` uses. A chat template ships with a model and is untrusted input;
the sandbox refuses both the attribute escape hatches (`__class__` and friends)
and mutation of the caller's own containers.

`strftime_now` is answered natively. Through Python it costs a call into the
interpreter, `datetime.now()`, `wcsftime_l`, and `tzset` on every call — and
`tzset` reads `TZ` under a process-wide lock, which is exactly what must not be
on a render path in a free-threaded build.

---

## Compatibility, and how it is verified

Compatibility is not asserted, it is gated. Every template in the corpus is
rendered on both engines against every fixture, and the two outputs are
compared **byte for byte**:

```
89,188 / 89,188 pairs   0 mismatches   0 errors
```

Three properties of that gate are worth knowing, because each exists to close a
way a compatibility claim can be hollow:

**A refusal is compared by its message.** A template guards its contract with
`raise_exception('...')`, and that text travels through both engines unchanged.
Comparing only "both raised" would hide two engines reaching _different_
guards.

**A reference error is not a skip.** If Jinja2 raises and HyperDjango renders,
that is a mismatch, not an untestable case. Skipping whenever the reference
produced nothing to compare against is how a divergence hides in exactly the
place it is most damaging.

**The reference is checked against upstream.** The Jinja2 side is verified
against a `transformers` clone rather than a local reproduction of it, so the
thing being matched cannot quietly drift.

Beyond the corpus there is a construct-level differential fuzzer, a
malformed-template suite covering what must be _refused_, and a render-sequence
gate that renders each template repeatedly against one context to prove the
engine carries no state between renders.

---

## Performance

Measured across 583 templates × 8 input shapes = 4,323 pairs, each timed only
after both engines produced identical bytes. Median microseconds per render:

| Input shape                | Templates | HyperDjango |  Jinja2 | HyperDjango, 8 threads | Jinja2, 8 threads |   Speedup |
| -------------------------- | --------: | ----------: | ------: | ---------------------: | ----------------: | --------: |
| Single turn                |       582 |     3.24 µs | 20.1 µs |        **1,172,669/s** |          39,003/s | **6.55×** |
| Reasoning enabled          |       571 |     6.72 µs | 37.9 µs |              647,506/s |          15,574/s | **5.51×** |
| Chat, 17 messages          |       572 |     25.5 µs |  119 µs |              144,792/s |           2,680/s | **4.85×** |
| RAG documents              |       578 |     8.36 µs | 26.7 µs |              486,440/s |          28,670/s | **4.76×** |
| Vision content             |       360 |     5.95 µs | 29.0 µs |              536,140/s |          15,931/s | **4.68×** |
| Long context, 129 messages |       572 |      164 µs |  788 µs |               18,859/s |             104/s | **4.73×** |
| Tool calling               |       508 |     21.9 µs | 82.5 µs |              186,033/s |           7,362/s | **4.08×** |
| Rich tool schemas          |       580 |     24.0 µs | 46.5 µs |              188,878/s |          13,299/s | **3.33×** |

Latency is single-render median; the throughput columns are measured
concurrent renders/sec across 8 threads in one process, for each engine.

Corpus-wide: **median 4.90×**, **8.75×** at the 90th percentile, faster on
**99.1%** of the 4,323 measured pairs — and the per-template gate holds
besides: **every measured template is faster than Jinja2**, at rendering and
at compiling.

The spread is between _templates_, not between runs — which is the spread that
matters when the claim is about a corpus rather than about one benchmark.

### Compiling

Compiling is a first-request cost, paid again whenever a process starts cold. Measured
once per template, since it does not depend on the input:

|                | HyperDjango |  Jinja2 |  Speedup |
| -------------- | ----------: | ------: | -------: |
| Median compile |     55.4 µs | 8.33 ms | **159×** |
| Compiles/sec   |      18,044 |     120 |          |

---

## Concurrency

CPython 3.14's free-threaded build removes the GIL, which makes a template
engine's concurrency behaviour a real question rather than a theoretical one.
HyperDjango's render path shares nothing between threads — no locks, no
`threading.local`, no contended reference counts — and the numbers are what
that buys. Renders per second across all threads, each thread with its own
templates and its own context:

| Input shape                 | HyperDjango 1t |        2t |        4t |            8t | Jinja2 1t |      2t |      4t |      8t |    Ahead |
| --------------------------- | -------------: | --------: | --------: | ------------: | --------: | ------: | ------: | ------: | -------: |
| **Hot path (one template)** |        836,091 | 1,654,412 | 3,175,220 | **5,777,431** |   115,777 | 172,636 | 255,709 | 255,337 |      23× |
| Single turn, 8-template mix |        218,316 |   426,057 |   775,744 | **1,172,669** |    27,712 |  43,976 |  55,434 |  39,003 |      30× |
| Reasoning enabled           |        108,340 |   208,507 |   382,731 |       647,506 |    15,632 |  21,473 |  25,542 |  15,574 |      42× |
| Vision content              |         91,346 |   175,973 |   328,990 |       536,140 |    14,787 |  22,095 |  25,831 |  15,931 |      34× |
| RAG documents               |         98,635 |   184,817 |   336,233 |       486,440 |    19,775 |  31,936 |  39,262 |  28,670 |      17× |
| Rich tool schemas           |         32,181 |    62,323 |   114,195 |       188,878 |    11,420 |  17,491 |  21,991 |  13,299 |      14× |
| Tool calling                |         36,095 |    67,544 |   121,507 |       186,033 |     7,811 |  11,569 |  13,472 |   7,362 |      25× |
| Chat, 17 messages           |         25,076 |    47,267 |    87,804 |       144,792 |     4,081 |   5,660 |   5,458 |   2,680 |      54× |
| Long context, 129 msgs      |          2,893 |     5,598 |    10,561 |        18,859 |       260 |     306 |     229 | **104** | **181×** |

The hot path is a server fronting one model — which is what most serving
deployments are — and it is where the engine peaks: **5,777,431 renders a
second in one process** against Jinja2's 255,337. Jinja2 goes **backwards**
past four threads on every shape — on long context it falls to 104/s at 8
threads, below a QUARTER of its own single-thread rate, while HyperDjango
serves 18,859/s on the same workload. On the 17-message shape the lead is
**54× at 8 threads and 90× at 24**.

There is no interpreter penalty left for threading: the hot path through one
process (7.2× scaling) matches a fleet of separate processes (7.0×) — the
render path shares nothing, so threads behave like processes that happen to
share an address space.

### Worker processes

Serving fleets run worker processes, and the story holds there too —
independent interpreters, every worker timing its own window so no startup
lands in the throughput:

| Input shape       |       1 |       2 |       4 |     8 workers | Ahead of Jinja2 |
| ----------------- | ------: | ------: | ------: | ------------: | --------------: |
| Single turn       | 241,814 | 486,390 | 951,239 | **1,651,030** |            8.5× |
| Chat, 17 messages |  29,385 |  57,795 | 114,956 |       209,869 |            6.8× |

---

## Running the benchmark yourself

The whole grid, archived into the shared benchmark history and charted beside
the HTTP and WebSocket suites:

```bash
uv run python -m benchmarks.core.runner --suite templates --label my-run
uv run python -m benchmarks.core.runner --suite templates --quick   # ~40 templates
```

The standalone report page — headline figures, distribution, per-shape
breakdown, thread scaling, and the searchable per-template grid:

```bash
uv run python -m benchmarks.chat_templates.report
# -> benchmarks/chat_templates/out/report.html
```

The compatibility gate, which is the one to run before believing any of the
numbers:

```bash
uv run python benchmarks/chat_templates/probe_compat.py \
    --dir benchmarks/chat_templates/templates_top
```
