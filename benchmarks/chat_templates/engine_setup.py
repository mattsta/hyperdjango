"""
One HyperDjango engine, configured to match HuggingFace's Jinja environment.

An apples-to-apples comparison needs BOTH engines to see the same environment,
not just the same template text. HuggingFace's
`_cached_compile_jinja_template` sets three things beyond stock Jinja, and a
renderer missing any of them produces different bytes for reasons that have
nothing to do with engine quality:

  trim_blocks / lstrip_blocks   whitespace handling
  raise_exception(msg)          templates call it to REJECT bad input; without
                                it our render silently continues where the
                                reference raises
  strftime_now(fmt)             current date; templates put it in the system
                                prompt, so its absence blanks that line

`tojson` is native in our engine and already accepts HF's keyword arguments.

Every harness in this directory builds its engine here so they cannot drift
apart -- a probe that passes because it configured the engine differently from
the benchmark is worse than no probe.
"""

from hyperdjango.templating import TemplateEngine, strftime_now


class TemplateRejected(RuntimeError):
    """Raised by `raise_exception`, mirroring jinja2.TemplateError.

    Templates use it deliberately (unsupported content type, malformed tool
    call), so it is a legitimate outcome of a render, not a harness failure.
    """


def _raise_exception(message: str = "") -> str:
    raise TemplateRejected(message)


def _strftime_now(fmt: str) -> str:
    # The engine's own, which answers the common directives natively and falls
    # back to `datetime` for the rest. Both engines still produce the same
    # string; the corpus comparison proves it.
    return strftime_now(fmt)


def build_engine(
    ignore_rejections: bool = False, undefined: str = "silent"
) -> TemplateEngine:
    """A TemplateEngine configured like HuggingFace's environment.

    `ignore_rejections` renders each template PAST its own `raise_exception`
    guards. It is deliberately NOT the default and must never be used for a
    parity comparison: the reference has no such setting, so every guarded
    input would look like HyperDjango rendering where the reference raises —
    which is the exact divergence the raise fixtures exist to catch.

    What it is for is looking at the region BEHIND a guard, which no input can
    reach while the guard stands.

    `undefined` is the engine's undefined mode (silent, strict or debug), the
    counterpart of `build_hf_environment(undefined=)`'s Undefined class.
    """
    engine = TemplateEngine(
        ignore_template_rejections=ignore_rejections,
        # Chat templates emit raw control tokens like <|im_start|>;
        # HTML-escaping them would corrupt every output.
        autoescape=False,
        auto_reload=False,
        # ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)
        trim_blocks=True,
        lstrip_blocks=True,
        # IMMUTABLE-sandboxed, as the reference is. A chat template is
        # untrusted input — it ships with a model — and the environment it is
        # rendered in refuses both the escape hatches (`__class__` and
        # friends) and mutation of the caller's own containers. Rendering
        # unsandboxed made a template that calls `context.update(...)` succeed
        # here and raise there, which is a difference in what the two engines
        # ALLOW, not merely in what they print.
        sandboxed=True,
        undefined=undefined,
    )
    engine.add_global("raise_exception", _raise_exception)
    engine.add_global("strftime_now", _strftime_now)
    return engine
