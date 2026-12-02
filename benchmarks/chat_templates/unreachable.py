"""
Branches no input can reach, and why.

Branch coverage over the corpus cannot honestly aim at 100%, because some arms
are dead in the TEMPLATE, not merely unvisited by our fixtures. A template that
assigns `system_message` in both arms of an earlier `if/else` and then asks `if
system_message is defined` has written an `else` nobody will ever execute; no
conversation reaches it, and no fixture can be written that does.

Left unrecorded, those arms are indistinguishable from a missing fixture, and
the coverage number never converges — every pass rediscovers them and spends
its time re-deriving that they are unreachable. Recorded here, with the reason,
they stop being work: `template_coverage.py` splits the uncovered arms into
KNOWN-DEAD and GAP, and the gap is the only number that has to go to zero.

An entry is a claim about the template's own control flow, and it must be
checkable by reading the template. A missing fixture is NOT a reason to add an
entry — write the fixture.

`condition` is matched against the label `template_coverage.py` prints, which
is the arm's source text with whitespace collapsed; an `else` is printed as
`else of <the condition it is the else of>`. An empty `templates` means the
reason is structural and holds wherever the condition appears; otherwise the
entry applies only to the templates named.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DeadArm:
    """One branch that no input can take, and the reason it cannot be taken."""

    condition: str
    reason: str
    templates: frozenset[str] = frozenset()

    def covers(self, template: str, label: str) -> bool:
        if label != self.condition:
            return False
        return not self.templates or template in self.templates


_NEMOTRON = frozenset(
    {
        "nvidia_NVIDIA-Nemotron-3-Nano-30B-A3B-BF16",
        "nvidia_NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4",
        "nvidia_NVIDIA-Nemotron-3-Ultra-550B-A55B-NVFP4",
        "nvidia_NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4",
        "nvidia_Nemotron-Cascade-2-30B-A3B",
        "nvidia_Nemotron-Labs-Diffusion-8B",
        # Same template lineage, arriving in the corpus later and under other
        # names. Each was checked the same way: `system_message` assigned in both
        # arms of the if/else above, so the `else` and everything nested in it
        # cannot be reached.
        "HebArabNlpProject_Hebatron",
        "greghavens_fabletron-nemotron-3-super-120b-NVFP4",
        "ibm-granite_granite-4.2-3b-nvfp4",
    }
)


DEAD_ARMS: tuple[DeadArm, ...] = (
    DeadArm(
        condition="else of if system_message is defined",
        reason="the template assigns `system_message` in BOTH arms of an "
        "earlier if/else — from `messages[0]` when the first turn is a "
        "system one, and to a literal otherwise — so it is defined on "
        "every path and the else is dead. Assigning the empty string in "
        "the second arm still DEFINES the name.",
        templates=_NEMOTRON,
    ),
    DeadArm(
        condition="if tools is iterable and tools | length > 0",
        reason="this copy sits inside the dead `else of if system_message is "
        "defined` above. The same condition appears again at the top "
        "level of each of these templates, and that one is reached.",
        templates=_NEMOTRON,
    ),
    DeadArm(
        condition="if has_object_variants and param_spec.oneOf|length > 1",
        reason="`has_object_variants` is set by a `{% set %}` INSIDE the "
        "`{% for variant in param_spec.oneOf %}` loop above it. A plain "
        "`set` does not escape a loop scope in Jinja — that is what "
        "`namespace()` is for — so the flag is still false when the "
        "condition reads it, whatever the schema. Dead for every input, "
        "and a bug in the template rather than in any engine.",
    ),
    *tuple(
        DeadArm(
            condition=f"{kw} yesterday_year == '{year}'",
            reason="the year comes from `strftime_now`, so on any one run "
            "exactly one arm of this ladder is live and the rest cannot "
            "be taken. No fixture controls it — the clock does — and "
            "both engines read the same clock, so the arm that IS live "
            "is compared. Reaching the others would need the system "
            "date moved, which would make the corpus comparison depend "
            "on when it ran.",
        )
        for year in ("1970", *(str(y) for y in range(2020, 2041)))
        for kw in ("if", "elif", "else of if")
    ),
    *tuple(
        DeadArm(
            condition=f"{kw} yesterday_{unit} == '{value:02d}'",
            reason="one arm of a date ladder, live only on the calendar day "
            "that matches. `strftime_now` reads the real clock, which "
            "no fixture sets and both engines read alike, so the arm "
            "that IS live is compared and the rest cannot be. Reaching "
            "them would mean moving the system date, which would make "
            "the corpus comparison depend on when it ran.",
        )
        for unit, limit in (("day", 31), ("month", 12))
        for value in range(1, limit + 1)
        for kw in ("if", "elif", "else of if")
    ),
    DeadArm(
        condition="else of if messages | length != 0",
        reason="the only input that reaches this else is an empty message "
        "list, and these templates subscript `messages[0]['role']` "
        "before they get here. The reference fails on that subscript "
        "too — `list object has no element 0` — so both engines refuse "
        "the input in agreement, and no render survives to the arm.",
        templates=frozenset(
            {
                "KISTI-KONI_KONI-Llama3.1-8B-Instruct-20241024",
                "RedHatAI_Llama-3.2-1B-Instruct-FP8-dynamic",
                "baseten_Llama-3.2-3B-Instruct-pythonic",
                "casperhansen_llama-3.3-70b-instruct-awq",
                "trl-internal-testing_tiny-Llama4ForCausalLM",
            }
        ),
    ),
    *tuple(
        DeadArm(
            condition=cond,
            reason="the template NORMALISES `reasoning_effort` before this "
            "point: absent becomes 'no_think', and anything outside "
            "high/low/no_think raises. By the time these run the name "
            "is always one of the three, so it is always a non-empty "
            "string and always in the set the arm above tests — the "
            "else cannot be taken by any input the template accepts.",
            templates=frozenset({"tencent_Hy3-FP8", "tencent_Hy3-preview"}),
        )
        for cond in (
            "else of if reasoning_effort is defined and reasoning_effort is "
            "string and reasoning_effort != ''",
            "else of if reasoning_effort is defined and reasoning_effort in "
            "['low', 'high']",
        )
    ),
    DeadArm(
        condition="if not sys_ns.is_first_block",
        reason="the system prompt is assembled from blocks, and each block "
        "emits a separator when it is not the first. The provider "
        "block is rendered FIRST and unconditionally, so its own copy "
        "of that test can never be true — the flag is still at its "
        "initial value when it runs. The copies in the later blocks are "
        "reached.",
        templates=frozenset(
            {
                "nota-ai_Solar-Open2-250B-Nota-NVFP4",
                "upstage_Solar-Open2-250B",
            }
        ),
    ),
    DeadArm(
        condition="if messages[0]['role'] != 'system' and default_system_message != ''",
        reason="the template opens with `set default_system_message = ''` and "
        "never assigns it again, so the second half of this condition "
        "is false whatever the caller passes. A context value of the "
        "same name is shadowed by that assignment.",
        templates=frozenset({"nvidia_Mistral-Medium-3.5-128B-NVFP4"}),
    ),
    DeadArm(
        condition="elif false == true",
        reason="a literal contradiction. The template compares the constant "
        "`false` against `true`, which no input changes.",
    ),
    DeadArm(
        condition="elif false == true and not '<<SYS>>' in messages[0]['content']",
        reason="the same literal contradiction, guarding the same default-prompt "
        "arm. Whatever the second half evaluates to, the first half is "
        "false. A sibling template writes the flag as a NAME rather than "
        "the constant, and there the arm is reachable — this one is the "
        "copy where the name was baked in.",
    ),
    DeadArm(
        condition="else of if strftime_now is defined",
        reason="`strftime_now` is a global the chat-template environment always "
        "installs, so the name is defined on every render and no input "
        "can take the else.",
    ),
    DeadArm(
        condition="else of if messages | length != 0",
        reason="the template reads `messages[0]['role']` before it reaches "
        "this length test, so an empty conversation raises there and "
        "never arrives. The guard is real code that a differently "
        "ordered template would reach; in this one it is dead, and both "
        "engines agree by raising in the same place.",
        templates=frozenset(
            {
                "SmallDoge_Doge-320M",
                "nvidia_Llama-3.1-Nemotron-70B-Instruct-HF",
                "unsloth_Llama-3.2-11B-Vision-Instruct",
                "OliverSundaram_Llama-3.2-1B-MathCodeInstruct-5k",
            }
        ),
    ),
    DeadArm(
        condition="else of if enable_thinking is defined and enable_thinking is false",
        reason="the template assigns `enable_thinking = false` on its first "
        "line and never reassigns it, so the condition is true on every "
        "render. A sibling template assigns TRUE on line 3 and there "
        "the other arm is the dead one — same construct, opposite "
        "half, which is why both are named individually.",
        templates=frozenset(
            {
                "DavidAU_Qwen3.5-9B-Claude-4.6-HighIQ-INSTRUCT-HERETIC-UNCENSORED",
            }
        ),
    ),
    DeadArm(
        condition="if enable_thinking is defined and enable_thinking is false",
        reason="the template assigns `enable_thinking = True` near the top and "
        "never reassigns it, so this arm cannot be taken. The caller's "
        "value is overwritten before it is ever read.",
        templates=frozenset(
            {
                "Ngixdev_OmniCoder-Qwen3.5-9B-Claude-4.6-Opus-Uncensored-v2-GGUF",
            }
        ),
    ),
    DeadArm(
        condition="if type_value is none",
        reason="the macro's `none` arm cannot be reached from any of its call "
        "sites. One is guarded by `if item_value is not none` two lines "
        "above the call; one passes `vtype if vtype else 'object'`, "
        "which is never none by construction; one is guarded by "
        "`params['type']` being truthy; and the rest pass the literal "
        "'object'. The arm is written for a caller that does not exist.",
        templates=frozenset({"llmfan46_gemma-4-31B-it-uncensored-heretic"}),
    ),
    DeadArm(
        condition="if messages|length == 0",
        reason="the template reads `messages[0]['role']` before it asks about "
        "the length, so an empty conversation raises there and never "
        "arrives — the same ordering that makes the `!= 0` else dead in "
        "the Llama family, written the other way round.",
        templates=frozenset({"nvidia_NVIDIA-Nemotron-Nano-12B-v2-VL-FP8"}),
    ),
    DeadArm(
        condition="if reasoning_instructions",
        reason="the template assigns `reasoning_instructions = ''` and never "
        "reassigns it, so the name is falsy on every render however the "
        "caller sets it. The block it guards is written and dead.",
        templates=frozenset(
            {
                "Atomic-Germ_Qwen3.8-Distilled-4B-NPU2",
                "goldhub_Qwen3.8-27B-BF16-INT4-W4A16-G32-AutoRound",
            }
        ),
    ),
    DeadArm(
        condition="if default_system_message != ''",
        reason="the template assigns `default_system_message = ''` and never "
        "reassigns it, so the comparison is false on every render. A "
        "caller value of the same name is overwritten before it is "
        "read.",
        templates=frozenset(
            {
                "mlx-community_Devstral-Small-2-24B-Instruct-2512-4bit",
                "sahilchachra_Leanstral-1.5-119B-A6B-NVFP4",
            }
        ),
    ),
    DeadArm(
        condition="if not enable_thinking | default(false)",
        reason="the template assigns `enable_thinking = true` on its first "
        "line, so the negation is false on every render.",
        templates=frozenset(
            {
                "DavidAU_gemma-4-31B-it-Mystery-Fine-Tune-HERETIC-UNCENSORED-Thinking-Instruct-GGUF",
            }
        ),
    ),
    DeadArm(
        condition="if not sys_ns.is_first_block",
        reason="the first of four copies of this separator test, inside the "
        "block that renders the provider system prompt. That block runs "
        "before anything else can set the flag, so `is_first_block` is "
        "true whenever it is asked and the arm is dead by position. The "
        "other three copies are reachable and are reached.",
        templates=frozenset({"upstage_Solar-Open-100B"}),
    ),
    DeadArm(
        condition="elif not render_developer_instruction",
        reason="`render_tools_section` is assigned the literal `true` near the "
        "top and never reassigned. Both copies of this elif hang off a "
        "condition that follows from it: the first is the elif of "
        "`render_tools_section or ...`, and the second is the elif of "
        "`if rendered_platform_turn_chunk`, which the tools section "
        "sets on its way out. Neither guard can be false, so neither "
        "elif can be reached.",
        templates=frozenset(
            {
                "CohereLabs_North-Mini-Code-1.0",
                "CohereLabs_command-a-plus-05-2026-bf16",
                "KellHect_Borealis-Code-1.0",
            }
        ),
    ),
    DeadArm(
        condition="else of if render_platform_instruction_override",
        reason="an else with an EMPTY body: `{%- else %}{%- endif %}`. There "
        "is nothing to render and nothing to compare, so reaching it "
        "would add no coverage of the reference's behaviour.",
        templates=frozenset(
            {
                "CohereLabs_North-Mini-Code-1.0",
                "CohereLabs_command-a-plus-05-2026-bf16",
                "KellHect_Borealis-Code-1.0",
            }
        ),
    ),
)


def classify(template: str, label: str) -> DeadArm | None:
    """The entry explaining this unreached arm, or None if it is a real gap."""
    for arm in DEAD_ARMS:
        if arm.covers(template, label):
            return arm
    return None
