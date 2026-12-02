"""The embeddings client: text in, one ``VECTOR_DIM`` vector per text out.

Any OpenAI-compatible ``POST {EMBEDDINGS_API_URL}/embeddings`` provider
(OpenAI, Ollama, vLLM, Together …). The call goes through the platform's
outbound client, :func:`hyperdjango.outbound.request` — the target resolved
and pinned against a :class:`~hyperdjango.webhooks.TargetPolicy`, the whole
exchange under one deadline, the answer's body bounded — so every way the
provider can fail is a :class:`hyperdjango.outbound.OutboundFailed` naming
its kind, never a library exception escaping as a 500.

What the provider answers is checked before a vector is used: one row per
text, its ``index`` naming each text once, each vector exactly
``EMBEDDINGS_VECTOR_DIM`` floats. A vector of the wrong length would be
refused by the ``vector`` column at the INSERT (a 500 after the call was paid
for) or silently match nothing at a search; a short answer would pair texts
with the wrong vectors. Any of it is :class:`EmbeddingsFailed`, a 502 naming
what was wrong. Every call is counted in
``semantic_search_embeddings_requests_total{result}``.

A provider outage is not this replica's readiness: no replica can fix it, and
article pages that need no embedding still serve.

Settings (HYPER_* environment variables or .env):
    EMBEDDINGS_API_URL / _API_KEY / _MODEL / _VECTOR_DIM — the provider
    EMBEDDINGS_TIMEOUT_MS            — the whole exchange's deadline
    EMBEDDINGS_MAX_RESPONSE_BYTES    — the largest answer read
    EMBEDDINGS_ALLOW_HTTP            — development: a plain-http provider
    EMBEDDINGS_ALLOWED_PRIVATE_NETWORKS — development: CIDRs a provider on a
        non-public address may be at (Ollama / vLLM on loopback:
        ``["127.0.0.0/8", "::1/128"]``)
"""

from hyperdjango.conf import DEFAULTS, SettingDefinition, get_setting, register_setting
from hyperdjango.enums import Enum
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.webhooks import TargetPolicy

__all__ = [
    "MAX_BATCH",
    "EmbeddingsFailed",
    "EmbeddingsFailure",
    "embed_text",
    "embed_texts",
    "embeddings_configured",
]

ALLOW_HTTP = "EMBEDDINGS_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "EMBEDDINGS_ALLOWED_PRIVATE_NETWORKS"
TIMEOUT_MS = "EMBEDDINGS_TIMEOUT_MS"
MAX_RESPONSE_BYTES = "EMBEDDINGS_MAX_RESPONSE_BYTES"

register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: the embeddings provider may be plain http",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses the "
        "embeddings provider may be at (a local model server on loopback)",
    )
)
register_setting(
    SettingDefinition(
        name=TIMEOUT_MS,
        type=int,
        default=30_000,
        min_value=100,
        max_value=600_000,
        description="deadline for one whole embeddings exchange, in milliseconds",
    )
)
register_setting(
    SettingDefinition(
        name=MAX_RESPONSE_BYTES,
        type=int,
        default=32 * 1024 * 1024,
        min_value=1024,
        max_value=256 * 1024 * 1024,
        description="the largest embeddings answer read, in bytes",
    )
)

# This service's default provider is OpenAI's: stated in the DEFAULTS tier
# (env vars still override), because a caller default never wins over the
# platform's registered "" — passed to get_setting, it left every embedding
# call posting to "/embeddings".
DEFAULTS["EMBEDDINGS_API_URL"] = "https://api.openai.com/v1"
EMBEDDINGS_API_URL = get_setting("EMBEDDINGS_API_URL")
EMBEDDINGS_API_KEY = get_setting("EMBEDDINGS_API_KEY")
EMBEDDINGS_MODEL = get_setting("EMBEDDINGS_MODEL")
VECTOR_DIM = get_setting("EMBEDDINGS_VECTOR_DIM")

#: The most texts one call embeds: the seed batches to it, and a provider
#: answering more rows than it was sent is refused.
MAX_BATCH = 100


class EmbeddingsFailure(Enum):
    """Why an embeddings call produced no vectors."""

    STATUS = "status"  # the provider answered, not 200
    MALFORMED = "malformed"  # not JSON, or not the embeddings shape
    SHAPE = "shape"  # the wrong rows, indexes or vector length
    TRANSPORT = "transport"  # no whole answer (OutboundFailed)


class EmbeddingsFailed(Exception):
    """The provider gave no usable vectors — a 502 naming why."""

    def __init__(self, failure: EmbeddingsFailure, detail: str) -> None:
        super().__init__(f"embeddings provider: {detail}")
        self.failure = failure


# The message names the failure's kind and a fixed description, never the
# provider's body, so it is safe to show.
register_exception_status(EmbeddingsFailed, 502, safe_detail=True)

_requests_total = _tel_metrics.CounterVec(
    "semantic_search_embeddings_requests_total",
    "Embeddings provider calls, by result",
    ["result"],
)
_RESULT_OK = ("ok",)
_RESULT_UNCONFIGURED = ("unconfigured",)
_RESULT_OF: frozendict[EmbeddingsFailure, tuple[str]] = frozendict(
    {failure: (failure.value,) for failure in EmbeddingsFailure}
)


class _EmbeddingRow(BaseModel):
    index: int = VField(ge=0, lt=MAX_BATCH)
    embedding: list[float] = VField(min_length=VECTOR_DIM, max_length=VECTOR_DIM)


class _EmbeddingsAnswer(BaseModel):
    data: list[_EmbeddingRow] = VField(max_length=MAX_BATCH)


def embeddings_configured() -> bool:
    """Whether a provider key is set: without one nothing can be embedded."""
    return bool(EMBEDDINGS_API_KEY)


def _policy() -> TargetPolicy:
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


def _failed(
    failure: EmbeddingsFailure, detail: str, *, body: bytes = b""
) -> EmbeddingsFailed:
    """Count and log the failure; the operator's log may carry the start of
    the provider's answer, the caller's 502 never does."""
    _requests_total.inc_tuple(_RESULT_OF[failure])
    logger.warning(
        "embeddings call failed ({failure}): {detail} {body!r}",
        failure=failure.value,
        detail=detail,
        body=body[:300],
    )
    return EmbeddingsFailed(failure, detail)


def _vectors(body: bytes, count: int) -> list[list[float]]:
    """The answer's vectors in the order of the texts, or the refusal."""
    try:
        document = fast_json_loads(body.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        raise _failed(EmbeddingsFailure.MALFORMED, "the answer is not JSON") from None
    try:
        answer = _EmbeddingsAnswer.model_validate(document)
    except ValidationError, ValidationErrors, TypeError:
        raise _failed(
            EmbeddingsFailure.MALFORMED,
            f"the answer is not a list of {VECTOR_DIM}-float embeddings",
        ) from None
    rows = {row.index: row.embedding for row in answer.data}
    if len(answer.data) != count or sorted(rows) != list(range(count)):
        raise _failed(
            EmbeddingsFailure.SHAPE,
            f"{len(answer.data)} rows for {count} texts, or an index named twice",
        )
    return [rows[i] for i in range(count)]


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """One ``VECTOR_DIM`` vector per text, in order.

    Raises:
        HTTPException: 503 when no provider key is configured.
        EmbeddingsFailed: 502 — the provider gave no whole answer, answered
            other than 200, or answered something other than one vector of
            the configured dimension per text.
        ValueError: more than :data:`MAX_BATCH` texts, or none (a caller's
            error: batch before calling).
    """
    if not 0 < len(texts) <= MAX_BATCH:
        raise ValueError(f"embed 1 to {MAX_BATCH} texts per call, not {len(texts)}")
    if not embeddings_configured():
        _requests_total.inc_tuple(_RESULT_UNCONFIGURED)
        raise HTTPException(
            503, "Embeddings API not configured — set EMBEDDINGS_API_KEY"
        )
    payload = fast_json_dumps({"input": texts, "model": EMBEDDINGS_MODEL})
    try:
        answer = await request(
            "POST",
            f"{EMBEDDINGS_API_URL.rstrip('/')}/embeddings",
            policy=_policy(),
            max_bytes=get_setting(MAX_RESPONSE_BYTES),
            timeout_seconds=get_setting(TIMEOUT_MS) / 1000,
            body=payload,
            headers=(
                ("Authorization", f"Bearer {EMBEDDINGS_API_KEY}"),
                ("Content-Type", "application/json"),
            ),
        )
    except OutboundFailed as exc:
        raise _failed(EmbeddingsFailure.TRANSPORT, exc.kind.value) from None
    if answer.status != 200:
        raise _failed(
            EmbeddingsFailure.STATUS, f"answered {answer.status}", body=answer.body
        )
    vectors = _vectors(answer.body, len(texts))
    _requests_total.inc_tuple(_RESULT_OK)
    return vectors


async def embed_text(text: str) -> list[float]:
    """One text's vector (:func:`embed_texts` of one)."""
    return (await embed_texts([text]))[0]
