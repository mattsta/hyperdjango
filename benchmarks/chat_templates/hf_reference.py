"""
The HuggingFace chat-template rendering path, reproduced faithfully.

WHY THIS IS A REPRODUCTION AND NOT AN IMPORT
--------------------------------------------
`transformers.apply_chat_template` cannot be installed on this interpreter:
`transformers` hard-depends on `tokenizers`, which ships no wheel for
free-threaded CPython 3.14t and whose Rust build fails here. Importing the
module out of a source clone is no better -- `transformers/__init__.py` pulls
the same dependency chain.

But rendering a chat template never touches the tokenizer. It is pure Jinja2
plus a handful of HF-specific globals, all of which live in one function:
`_cached_compile_jinja_template` in
`src/transformers/utils/chat_template_utils.py`. That function is reproduced
below verbatim in behaviour.

Reproduction is only trustworthy if it is CHECKED, so `verify_against_clone()`
reads that function out of a real clone of huggingface/transformers and
asserts every element this module depends on is still present: the
environment class, both whitespace flags, the loopcontrols extension, the
`tojson` filter override, and the `raise_exception` / `strftime_now` globals.
If HuggingFace changes any of them, the benchmark fails loudly instead of
silently comparing against a stale reference.

Clone it with:

    git clone --depth 1 https://github.com/huggingface/transformers <path>

and point `HF_TRANSFORMERS_SRC` at it (or pass --transformers-src). The
verification is skipped with a warning if no clone is available, so the
benchmark still runs -- it just says so in the report.
"""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import jinja2
import jinja2.ext
from jinja2.sandbox import ImmutableSandboxedEnvironment

# Path within a transformers checkout to the file being reproduced.
_CHAT_UTILS_REL = Path("src/transformers/utils/chat_template_utils.py")

# Every construct this reproduction depends on. Each entry is a regex that
# must match inside `_cached_compile_jinja_template`.
_REQUIRED_CONSTRUCTS: tuple[tuple[str, str], ...] = (
    ("ImmutableSandboxedEnvironment", r"ImmutableSandboxedEnvironment\("),
    ("trim_blocks=True", r"trim_blocks\s*=\s*True"),
    ("lstrip_blocks=True", r"lstrip_blocks\s*=\s*True"),
    ("loopcontrols extension", r"jinja2\.ext\.loopcontrols"),
    ("tojson filter override", r"filters\[[\"']tojson[\"']\]"),
    ("raise_exception global", r"globals\[[\"']raise_exception[\"']\]"),
    ("strftime_now global", r"globals\[[\"']strftime_now[\"']\]"),
)


@dataclass(slots=True)
class CloneVerification:
    """Outcome of checking this reproduction against a transformers clone."""

    checked: bool
    clone_path: str = ""
    missing: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.checked and not self.missing and not self.error

    def describe(self) -> str:
        if not self.checked:
            return f"NOT VERIFIED against a transformers clone ({self.error})"
        if self.missing:
            return f"DRIFTED from {self.clone_path}: missing {', '.join(self.missing)}"
        return f"verified against {self.clone_path}"


# Where a clone is looked for when nothing points at one. Verification is the
# foundation every parity number rests on — a reproduction that has drifted
# from upstream makes 36,000 passing comparisons a measurement of the wrong
# thing — and it was silently OFF because it required an env var nobody had
# set. Searching the conventional places turns it on by default.
_CLONE_SEARCH_PATHS: tuple[str, ...] = (
    "~/repos/transformers",
    "~/transformers",
    "~/src/transformers",
)


def find_transformers_clone(explicit: str = "") -> str:
    """Locate a transformers checkout: explicit path, env var, then the usual
    places.

    Clone one with:

        git clone --depth 1 --filter=blob:none --sparse \\
            https://github.com/huggingface/transformers ~/repos/transformers
        cd ~/repos/transformers && git sparse-checkout set src/transformers
    """
    candidates = (
        explicit,
        os.environ.get("HF_TRANSFORMERS_SRC", ""),
        *_CLONE_SEARCH_PATHS,
    )
    for candidate in candidates:
        if not candidate:
            continue
        root = Path(candidate).expanduser()
        if (root / _CHAT_UTILS_REL).is_file():
            return str(root)
    return ""


def verify_against_clone(clone_path: str = "") -> CloneVerification:
    """Assert the reproduction below still matches upstream."""
    root = find_transformers_clone(clone_path)
    if not root:
        return CloneVerification(
            checked=False,
            error="no clone found; set HF_TRANSFORMERS_SRC or pass --transformers-src",
        )
    source = (Path(root) / _CHAT_UTILS_REL).read_text(encoding="utf-8")
    start = source.find("def _cached_compile_jinja_template")
    if start < 0:
        return CloneVerification(
            checked=True,
            clone_path=root,
            error="_cached_compile_jinja_template not found — upstream restructured",
        )
    # Bound the search to that function so a match elsewhere in the file
    # cannot make a removed construct look present.
    end = source.find("\ndef ", start + 1)
    body = source[start : end if end > 0 else len(source)]
    missing = [
        label for label, pattern in _REQUIRED_CONSTRUCTS if not re.search(pattern, body)
    ]
    return CloneVerification(checked=True, clone_path=root, missing=missing)


# ── The reproduction ─────────────────────────────────────────────────────────
#
# Mirrors `_cached_compile_jinja_template`. The AssistantTracker extension is
# omitted deliberately: it only records generation-token indices for
# `return_assistant_tokens_mask`, contributes nothing to rendered output, and
# is inactive unless a caller opts in. `{% generation %}` blocks are handled
# below so templates using them still parse.


def _raise_exception(message: str) -> None:
    raise jinja2.exceptions.TemplateError(message)


def _tojson(
    x: object,
    ensure_ascii: bool = False,
    indent: int | None = None,
    separators: tuple[str, str] | None = None,
    sort_keys: bool = False,
) -> str:
    # HF overrides Jinja's built-in tojson because the built-in HTML-escapes.
    return json.dumps(
        x,
        ensure_ascii=ensure_ascii,
        indent=indent,
        separators=separators,
        sort_keys=sort_keys,
    )


def _strftime_now(fmt: str) -> str:
    return datetime.now().strftime(fmt)


class _GenerationBlock(jinja2.ext.Extension):
    """Stand-in for HF's AssistantTracker.

    Parses `{% generation %}...{% endgeneration %}` and emits the body
    unchanged. HF's version additionally records the byte range of the body
    for assistant-token masking; that mask is not part of the rendered string,
    so for an output-equality and throughput comparison this is equivalent.
    """

    tags = {"generation"}

    def parse(self, parser: jinja2.parser.Parser) -> jinja2.nodes.Node:
        lineno = next(parser.stream).lineno
        body = parser.parse_statements(["name:endgeneration"], drop_needle=True)
        return jinja2.nodes.CallBlock(
            self.call_method("_emit"), [], [], body
        ).set_lineno(lineno)

    def _emit(self, caller: jinja2.runtime.Macro) -> str:
        return caller()


def build_hf_environment(
    undefined: type[jinja2.Undefined] = jinja2.Undefined,
) -> ImmutableSandboxedEnvironment:
    """The Jinja environment HF renders chat templates in. `undefined` is
    the Undefined class (HF's is the default one); the undefined matrix also
    compares StrictUndefined and DebugUndefined."""
    env = ImmutableSandboxedEnvironment(
        undefined=undefined,
        trim_blocks=True,
        lstrip_blocks=True,
        extensions=[_GenerationBlock, jinja2.ext.loopcontrols],
    )
    env.filters["tojson"] = _tojson
    env.globals["raise_exception"] = _raise_exception
    env.globals["strftime_now"] = _strftime_now
    return env


def compile_template(source: str) -> jinja2.Template:
    return build_hf_environment().from_string(source)


def render(template: jinja2.Template, /, **kwargs: object) -> str:
    """Render with the keyword names chat templates expect.

    HF passes `messages`, `tools`, `add_generation_prompt`, plus whatever the
    tokenizer config supplies; templates read them as bare names.

    POSITIONAL-ONLY, and that slash is load-bearing. A context variable may be
    called anything — an extraction family reads one named `template` — and
    without it that name collides with this parameter and the call fails with
    `render() got multiple values for argument 'template'`. The engine renders
    it fine, so the comparison reported 1,426 pairs where "the reference
    raised and the engine did not": a harness limitation dressed up as an
    engine defect.
    """
    return template.render(**kwargs)
