"""Thread-width bisect: ``User(...)`` construction and ``model_validate_strings``.

A diagnostic, run by hand
(``uv run python scripts/bench_validation_slowpaths_scaling.py``); not a test
and not part of the scaling registry, whose rows (``auth_user_construct``,
``model_validate_strings``) the orchestrator's sweep measures. Each row takes
one piece of those two paths on its own, so the piece that holds the whole
below the machine's control is named by measurement rather than by reading.

Every row is reported as its speedup and as a fraction of the machine's
no-shared-state control measured in the same run. The report is written to
``logs/bench_validation_slowpaths_scaling.txt`` and its path printed. Pass row
names as arguments to measure only those.

First runs (2026-09-25, Apple Silicon, ReleaseFast, a loaded host — load
average 20-36, so read the direction), percent of control at 24 threads:
``instance_materialise_dict`` 16 % against ``instance_hand_dict`` 103 % (the
native init asked the instance for its dict); ``user_native_init_only`` 27 %
→ 81-140 % once the dict is handed over and the specs capsule pinned;
``user_post_init_only`` 108 % and the ``unicodedata`` rows 91-103 % (the
canonicalisation hook was never the cap); ``shape_no_post_init`` and
``shape_no_timestamps`` 27-29 % alike (TimestampMixin was not the cap) →
105-114 % after the fast ``__init__`` became a pinned top-level function;
``fast_init_closure_cells`` 24-29 %, the same pinned 30 %,
``fast_init_defaults_pinned`` 87 % (both the nested function and its cells
cap); ``mvs_coerce_suppress`` 6 % and ``mvs_coerce_try`` 4-7 % (the suppress
was not the cap — the per-call annotation unwrap is);
``mvs_isinstance_model_class`` 10 % → 101 %, ``mvs_config_lookup`` 4 % → 95 %
after pinning; ``mvs_whole`` 10 % → 87 %.
"""

import contextlib
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from benchmarks.scaling.core import measure_control, measure_scaling
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango import _hyperdjango_native as _native
from hyperdjango.auth.user import User, normalize_email, normalize_username
from hyperdjango.conf import parse_bool
from hyperdjango.immortal import immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.config import get_config_value
from hyperdjango.validation.core.model import _unwrap_optional

THREADS: tuple[int, ...] = (1, 8, 24)
SECONDS = 0.5
REPEATS = 3
REPORT = Path("logs/bench_validation_slowpaths_scaling.txt")


class _UserShapeNoPostInit(TimestampMixin, Model):
    """User's columns and mixin, without the canonicalising post-init hook."""

    class Meta:
        table = "bench_e6_user_shape"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(unique=True)
    email: str = Field(default="")
    password_hash: str = Field(default="", exclude=True, editable=False)
    first_name: str = Field(default="")
    last_name: str = Field(default="")
    is_active: bool = Field(default=True, editable=False)
    is_staff: bool = Field(default=False, editable=False)
    is_superuser: bool = Field(default=False, editable=False)
    last_login: datetime | None = Field(default=None, editable=False)


class _UserShapeNoTimestamps(Model):
    """The same columns with neither the mixin nor the hook."""

    class Meta:
        table = "bench_e6_user_shape_nots"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(unique=True)
    email: str = Field(default="")
    password_hash: str = Field(default="", exclude=True, editable=False)
    first_name: str = Field(default="")
    last_name: str = Field(default="")
    is_active: bool = Field(default=True, editable=False)
    is_staff: bool = Field(default=False, editable=False)
    is_superuser: bool = Field(default=False, editable=False)
    last_login: datetime | None = Field(default=None, editable=False)


class _FormPayload(BaseModel):
    name: str
    age: int
    ratio: float
    active: bool


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    make_work: Callable[[int], Callable[[int], None]]


@dataclass(frozen=True, slots=True)
class Measured:
    name: str
    ops: dict[int, float]
    speedup: dict[int, float]
    of_control: dict[int, float]


# ── User construction ───────────────────────────────────────────────────────


def _names(index: int) -> tuple[str, str]:
    return own_str(f"bench-user-{index}"), own_str(f"bench{index}@example.test")


def user_construct(index: int) -> Callable[[int], None]:
    build = User
    username, email = _names(index)

    def work(_i: int) -> None:
        build(username=username, email=email)

    return work


def user_native_init_only(index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = User
    init = _native.init_model_full
    specs = User.__dhi_compiled_specs__
    mode = User.__dhi_extra_mode_int__
    username, email = _names(index)

    def work(_i: int) -> None:
        init(new(cls), {"username": username, "email": email}, specs, mode)

    return work


def user_post_init_only(index: int) -> Callable[[int], None]:
    username, email = _names(index)
    user = User(username=username, email=email)
    hook = User.model_post_init

    def work(_i: int) -> None:
        hook(user, None)

    return work


def normalize_pair(index: int) -> Callable[[int], None]:
    username, email = _names(index)
    nu = normalize_username
    ne = normalize_email

    def work(_i: int) -> None:
        nu(username)
        ne(email)

    return work


def unicodedata_by_module_attr(index: int) -> Callable[[int], None]:
    username, email = _names(index)

    def work(_i: int) -> None:
        unicodedata.normalize("NFKC", username)
        unicodedata.normalize("NFC", email)

    return work


def unicodedata_bound_local(index: int) -> Callable[[int], None]:
    username, email = _names(index)
    normalize = unicodedata.normalize

    def work(_i: int) -> None:
        normalize("NFKC", username)
        normalize("NFC", email)

    return work


def str_isascii_pair(index: int) -> Callable[[int], None]:
    username, email = _names(index)

    def work(_i: int) -> None:
        username.isascii()
        email.isascii()

    return work


def shape_no_post_init(index: int) -> Callable[[int], None]:
    build = _UserShapeNoPostInit
    username, email = _names(index)

    def work(_i: int) -> None:
        build(username=username, email=email)

    return work


def shape_no_timestamps(index: int) -> Callable[[int], None]:
    build = _UserShapeNoTimestamps
    username, email = _names(index)

    def work(_i: int) -> None:
        build(username=username, email=email)

    return work


def user_from_record(index: int) -> Callable[[int], None]:
    username, email = _names(index)
    record = User(username=username, email=email).__dict__.copy()
    for key in (
        "__pydantic_fields_set__",
        "__pydantic_extra__",
        "__pydantic_private__",
    ):
        del record[key]
    record["id"] = 7
    hydrate = User.from_record

    def work(_i: int) -> None:
        hydrate(record)

    return work


# ── model_validate_strings ──────────────────────────────────────────────────


def _payload() -> dict[str, str]:
    return {
        "name": own_str("alice"),
        "age": own_str("37"),
        "ratio": own_str("0.75"),
        "active": own_str("yes"),
    }


def mvs_whole(_index: int) -> Callable[[int], None]:
    validate = _FormPayload.model_validate_strings
    payload = _payload()

    def work(_i: int) -> None:
        validate(payload)

    return work


def _coerce_suppress(fields, obj: dict[str, str]) -> dict[str, object]:
    data = dict(obj)
    for key, value in list(data.items()):
        field_data = fields.get(key)
        base_type = _unwrap_optional(field_data["base_type"])
        if base_type is int:
            with contextlib.suppress(ValueError, TypeError):
                data[key] = int(value)
        elif base_type is float:
            with contextlib.suppress(ValueError, TypeError):
                data[key] = float(value)
        elif base_type is bool:
            data[key] = parse_bool(value)
    return data


def _coerce_try(fields, obj: dict[str, str]) -> dict[str, object]:
    data = dict(obj)
    for key, value in list(data.items()):
        field_data = fields.get(key)
        base_type = _unwrap_optional(field_data["base_type"])
        if base_type is int:
            with contextlib.suppress(ValueError, TypeError):
                data[key] = int(value)
        elif base_type is float:
            with contextlib.suppress(ValueError, TypeError):
                data[key] = float(value)
        elif base_type is bool:
            data[key] = parse_bool(value)
    return data


def mvs_coerce_suppress(_index: int) -> Callable[[int], None]:
    fields = _FormPayload.__dhi_fields__
    payload = _payload()

    def work(_i: int) -> None:
        _coerce_suppress(fields, payload)

    return work


def mvs_coerce_try(_index: int) -> Callable[[int], None]:
    fields = _FormPayload.__dhi_fields__
    payload = _payload()

    def work(_i: int) -> None:
        _coerce_try(fields, payload)

    return work


def mvs_model_validate_by_name(_index: int) -> Callable[[int], None]:
    cls = _FormPayload
    data = _coerce_try(cls.__dhi_fields__, _payload())

    def work(_i: int) -> None:
        cls.model_validate(data, strict=None, context=None)

    return work


def mvs_model_validate_function(_index: int) -> Callable[[int], None]:
    cls = _FormPayload
    validate = BaseModel.__dict__["model_validate"].__func__
    data = _coerce_try(cls.__dhi_fields__, _payload())

    def work(_i: int) -> None:
        validate(cls, data, strict=None, context=None)

    return work


def mvs_native_init_only(_index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = _FormPayload
    init = _native.init_model_full
    specs = cls.__dhi_compiled_specs__
    mode = cls.__dhi_extra_mode_int__
    data = _coerce_try(cls.__dhi_fields__, _payload())

    def work(_i: int) -> None:
        init(new(cls), data, specs, mode)

    return work


def instance_new_only(_index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = User

    def work(_i: int) -> None:
        new(cls)

    return work


def instance_materialise_dict(_index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = User

    def work(_i: int) -> None:
        new(cls).__dict__  # noqa: B018 - the read is the subject

    return work


def instance_hand_dict(index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = User
    username, email = _names(index)

    def work(_i: int) -> None:
        instance = new(cls)
        instance.__dict__ = {"username": username, "email": email}

    return work


def mvs_isinstance_model_class(_index: int) -> Callable[[int], None]:
    cls = _FormPayload
    data = _coerce_try(cls.__dhi_fields__, _payload())

    def work(_i: int) -> None:
        isinstance(data, cls)

    return work


def mvs_config_lookup(_index: int) -> Callable[[int], None]:
    cls = _FormPayload
    lookup = get_config_value

    def work(_i: int) -> None:
        lookup(cls.model_config, "from_attributes", False)

    return work


def _init_by_closure(compiled, mode):
    init = _native.init_model_full

    def construct(instance, **kwargs):
        init(instance, kwargs, compiled, mode)

    return construct


def _init_by_default(compiled, mode):
    def construct(instance, _compiled=compiled, _mode=mode, /, **kwargs):
        _native.init_model_full(instance, kwargs, _compiled, _mode)

    return construct


_SHAPE = _UserShapeNoTimestamps
_BY_CLOSURE = _init_by_closure(
    _SHAPE.__dhi_compiled_specs__, _SHAPE.__dhi_extra_mode_int__
)
_BY_DEFAULT = _init_by_default(
    _SHAPE.__dhi_compiled_specs__, _SHAPE.__dhi_extra_mode_int__
)
_BY_CLOSURE_PINNED = immortal(
    _init_by_closure(_SHAPE.__dhi_compiled_specs__, _SHAPE.__dhi_extra_mode_int__)
)
_BY_DEFAULT_PINNED = immortal(
    _init_by_default(_SHAPE.__dhi_compiled_specs__, _SHAPE.__dhi_extra_mode_int__)
)


def fast_init_closure_cells_pinned(index: int) -> Callable[[int], None]:
    new = object.__new__
    username, email = _names(index)

    def work(_i: int) -> None:
        _BY_CLOSURE_PINNED(new(_SHAPE), username=username, email=email)

    return work


def fast_init_defaults_pinned(index: int) -> Callable[[int], None]:
    new = object.__new__
    username, email = _names(index)

    def work(_i: int) -> None:
        _BY_DEFAULT_PINNED(new(_SHAPE), username=username, email=email)

    return work


def fast_init_closure_cells(index: int) -> Callable[[int], None]:
    new = object.__new__
    username, email = _names(index)

    def work(_i: int) -> None:
        _BY_CLOSURE(new(_SHAPE), username=username, email=email)

    return work


def fast_init_defaults(index: int) -> Callable[[int], None]:
    new = object.__new__
    username, email = _names(index)

    def work(_i: int) -> None:
        _BY_DEFAULT(new(_SHAPE), username=username, email=email)

    return work


def shape_native_init_only(index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = _SHAPE
    init = _native.init_model_full
    specs = cls.__dhi_compiled_specs__
    mode = cls.__dhi_extra_mode_int__
    username, email = _names(index)

    def work(_i: int) -> None:
        init(new(cls), {"username": username, "email": email}, specs, mode)

    return work


def kwargs_call_only(index: int) -> Callable[[int], None]:
    username, email = _names(index)

    def target(instance, **kwargs):
        return kwargs

    def work(_i: int) -> None:
        target(None, username=username, email=email)

    return work


ROWS: tuple[Row, ...] = (
    Row("fast_init_closure_cells_pinned", fast_init_closure_cells_pinned),
    Row("fast_init_defaults_pinned", fast_init_defaults_pinned),
    Row("shape_native_init_only", shape_native_init_only),
    Row("kwargs_call_only", kwargs_call_only),
    Row("fast_init_closure_cells", fast_init_closure_cells),
    Row("fast_init_defaults", fast_init_defaults),
    Row("mvs_isinstance_model_class", mvs_isinstance_model_class),
    Row("mvs_config_lookup", mvs_config_lookup),
    Row("instance_new_only", instance_new_only),
    Row("instance_materialise_dict", instance_materialise_dict),
    Row("instance_hand_dict", instance_hand_dict),
    Row("user_construct", user_construct),
    Row("user_native_init_only", user_native_init_only),
    Row("user_post_init_only", user_post_init_only),
    Row("normalize_pair", normalize_pair),
    Row("unicodedata_by_module_attr", unicodedata_by_module_attr),
    Row("unicodedata_bound_local", unicodedata_bound_local),
    Row("str_isascii_pair", str_isascii_pair),
    Row("shape_no_post_init", shape_no_post_init),
    Row("shape_no_timestamps", shape_no_timestamps),
    Row("user_from_record", user_from_record),
    Row("mvs_whole", mvs_whole),
    Row("mvs_coerce_suppress", mvs_coerce_suppress),
    Row("mvs_coerce_try", mvs_coerce_try),
    Row("mvs_model_validate_by_name", mvs_model_validate_by_name),
    Row("mvs_model_validate_function", mvs_model_validate_function),
    Row("mvs_native_init_only", mvs_native_init_only),
)


def main() -> int:
    only = set(sys.argv[1:])
    control = measure_control(THREADS, SECONDS)
    control_speedup = {n: control.speedup_at(n) for n in THREADS}
    results: list[Measured] = []
    for row in ROWS:
        if only and row.name not in only:
            continue
        result = measure_scaling(
            row.make_work, THREADS, SECONDS, label=row.name, repeats=REPEATS
        )
        speedup = {n: result.speedup_at(n) for n in THREADS}
        ops = {p.threads: p.ops_per_sec for p in result.points}
        results.append(
            Measured(
                name=row.name,
                ops=ops,
                speedup=speedup,
                of_control={n: speedup[n] / control_speedup[n] for n in THREADS},
            )
        )
    lines = [
        "control speedup: "
        + ", ".join(f"{n}t={control_speedup[n]:.2f}x" for n in THREADS),
        f"{'row':30} {'1t ops/s':>12} {'8t %ctl':>8} {'24t ops/s':>12} "
        f"{'24t x':>6} {'24t %ctl':>8}",
    ]
    for m in results:
        lines.append(
            f"{m.name:30} {m.ops[1]:>12,.0f} {m.of_control[8] * 100:>7.0f}% "
            f"{m.ops[24]:>12,.0f} {m.speedup[24]:>6.2f} {m.of_control[24] * 100:>7.0f}%"
        )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"report: {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
