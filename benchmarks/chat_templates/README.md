# AI Chat Template Benchmark

Compares rendering of real model chat templates two ways:

- **HuggingFace** — the Jinja2 environment `transformers.apply_chat_template`
  renders in
- **HyperDjango** — the native Zig template engine

Correctness is a gate, not a column. A template is timed only if both engines
produce byte-identical output for every fixture; anything else is reported as
BLOCKED and excluded. A faster engine that renders a prompt differently is not
faster at the job.

## Current status: COMPLETE

Every construct and every template renders byte-identically with HuggingFace.

| measure                 | result                                                    |
| ----------------------- | --------------------------------------------------------- |
| feature matrix          | **132/132 constructs**                                    |
| top-84 corpus           | **436/436 fixture renders identical**, 0 compile failures |
| original four templates | **24/24 identical**                                       |
| implementation plan     | **9/9 tasks**                                             |
| template test suite     | **868/868**                                               |

68 of the corpus's 504 total rows are inputs the templates themselves reject
via `raise_exception`; both engines reject them alike, so the denominator is 436.

### Performance

**Re-measured 2026-10-10 on Python 3.15t (3.15.0rc3, free-threaded), Apple
M1 Max, commit 4ef9805a** — the corpus has grown since the record below
(542 templates measured per stage, 740 correctness-gated end-to-end rows,
against 80 and 30), so read the RATIO to HuggingFace (same run, same
templates) as the comparable figure, not the absolute medians.

| stage                     | HyperDjango | HuggingFace | ratio now | ratio at the previous record |
| ------------------------- | ----------- | ----------- | --------- | ---------------------------- |
| compile                   | 45.5 µs     | 7511 µs     | 165x      | 178x                         |
| render                    | **16.4 µs** | 84.2 µs     | **5.15x** | 1.30x                        |
| `render_string` (wrapper) | 17.5 µs     | 84.2 µs     | 4.82x     | 1.32x                        |
| serialize to cache        | 16.6 µs     | —           | —         | —                            |

End to end (`bench_chat_templates.py --seconds 2`): **median 6.65x**, range
2.22x–17.47x, p10 4.85x, p90 12.17x over 740 rows (was 1.86x over 30); no
row slower than HuggingFace. 105 rows BLOCKED, every one an input the
reference template itself rejects (`raise_exception` / a Jinja error in the
template) — none for an output difference. Time to first render: 479.5 µs vs
19,856 µs (Qwen3.8 plain), 152 µs vs 4,196 µs (chat_supported plain).

**Re-measured at the 3.15 cycle close (commit 02adcb84), same machine** — the
template engine did not change in the cycle, and the numbers say so: 586
templates per stage, compile 46.0 µs (164x), render **16.4 µs (5.22x)**,
`render_string` 17.4 µs (4.91x); end to end median **6.66x** over the same 740
rows (max 17.52x), the same 105 BLOCKED. One row
(`chat_supported/think_memory_markers_tools`) read 0.72x in that run with a
normal 3.1 µs median render — a stall inside its 2-second window, not a slow
render: re-timed alone five times it reads 4.65x–4.83x. Time to first render
437 µs vs 14,828 µs (Qwen3.8 plain), 154 µs vs 4,503 µs (chat_supported plain).

The record that follows is the earlier one, kept as history.

#### Previous record


Measured per STAGE (`bench_stages.py`), 80 templates, median:

| stage                     | HyperDjango  | HuggingFace | ratio           |
| ------------------------- | ------------ | ----------- | --------------- |
| compile                   | **44.7 µs**  | 7975 µs     | **178x faster** |
| render                    | **60.5 µs**  | 78.5 µs     | 1.30x faster    |
| `render_string` (wrapper) | 59.3 µs      | 78.5 µs     | 1.32x faster    |
| serialize to cache        | 15.5 µs      | —           | —               |
| `TemplateEngine()`        | 16.9 µs once | —           | —               |

The Python wrapper costs **1.6 µs per render, 3%** — it is not where time
goes. End to end (`bench_chat_templates.py`), 30 correctness-gated rows:
**median 1.86x, range 1.25x–3.62x** warm, and cold:

| renders      | HuggingFace    | HyperDjango | speedup |
| ------------ | -------------- | ----------- | ------- |
| first render | 15003 µs       | **385 µs**  | **39x** |
| 5            | 2845 µs/render | 67 µs       | 42.6x   |
| 500          | 70.7 µs        | 23.5 µs     | 3.0x    |
| 50,000       | 46.9 µs        | 21.6 µs     | 2.2x    |

**Correction.** An earlier revision of this file reported "2.5x slower to
first render". That was a harness bug, not a measurement: HuggingFace's cold
setup pre-compiled the template while ours did not, so HF's "first render"
excluded its ~8 ms compile and ours included ours. Both sides now do
compile-if-needed-then-render, which is what each does in production. Every
one of the 80 measured templates wins at the FIRST render.

## Setup

Two external pieces, deliberately **not** added to `pyproject.toml`:

1. **jinja2** — already a transitive dependency. Nothing to do.
2. **A transformers clone**, used only to verify the reference is faithful:

   ```bash
   git clone --depth 1 https://github.com/huggingface/transformers /tmp/transformers
   export HF_TRANSFORMERS_SRC=/tmp/transformers
   ```

`transformers` itself cannot be installed here: it hard-depends on
`tokenizers`, which has no wheel for free-threaded CPython 3.14t and whose
Rust build fails. Rendering a chat template never touches the tokenizer
though — it is pure Jinja2 plus three globals — so `hf_reference.py`
reproduces `_cached_compile_jinja_template` exactly and
`verify_against_clone()` reads the real function out of the clone to assert
the reproduction has not drifted. Without a clone the benchmark still runs and
says it is unverified.

## Use

```bash
# 1. fetch the corpus (templates/ is gitignored; manifest.json records hashes)
uv run --no-sync python benchmarks/chat_templates/fetch_templates.py

# 2. which constructs do we support?          <- the backlog
uv run --no-sync python benchmarks/chat_templates/feature_matrix.py
uv run --no-sync python benchmarks/chat_templates/feature_matrix.py --verbose

# 3. which real templates render identically?
uv run --no-sync python benchmarks/chat_templates/probe_compat.py

# 4. which exact tags fail to compile?        <- turns "template fails" into a line number
uv run --no-sync python benchmarks/chat_templates/bisect_template.py

# 5. latency + throughput on whatever passes the gate
uv run --no-sync python benchmarks/chat_templates/bench_chat_templates.py --seconds 2
```

`--no-sync` matters: `uv run` otherwise re-syncs the venv to `pyproject.toml`.

## Layout

| file                      | role                                                                    |
| ------------------------- | ----------------------------------------------------------------------- |
| `fetch_templates.py`      | pull chat templates from the Hub, write `manifest.json`                 |
| `hf_reference.py`         | HF's Jinja environment, reproduced + verified against a clone           |
| `conversations.py`        | conversation fixtures (simple, multiturn, tools, multimodal, reasoning) |
| `feature_matrix.py`       | one Jinja construct per row — the feature backlog                       |
| `bisect_template.py`      | per-tag compile bisection of a real template                            |
| `probe_compat.py`         | whole-template correctness diff                                         |
| `bench_chat_templates.py` | correctness-gated latency + throughput, cold-start curves               |
| `bench_stages.py`         | compile / render / serialize / deserialize measured separately          |
| `classify_mismatch.py`    | groups remaining diffs by CAUSE into a ranked backlog                   |
| `engine_setup.py`         | one engine factory matching HF's environment, shared by all harnesses   |
| `plan.py`                 | implementation plan whose status is computed from the matrix            |
| `templates_synthetic/`    | a realistic chat template built only from supported constructs          |

## Why the synthetic template exists

`templates_synthetic/chat_supported.jinja` has the shape of a real chat
template — system/user/assistant/tool turns, tool definitions, multimodal
content parts, a macro, namespace state. It existed to give a head-to-head
number while the real templates were still blocked. Now that all of them
render, it stays as a stable control: a fixed workload whose numbers are not
affected by a vendor revising a template upstream.
