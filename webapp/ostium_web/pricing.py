"""Pricing, auto-markup math, and upstream ``/models`` parsing.

Port of the pricing logic in ``crates/core/src/pricing.rs``. All rates are integer
nano-USD per token with exact integer arithmetic (no floats).

Sections: TokenRates/AutoPriceBasis → markup math → auto-markup decision logic → upstream `/models` parsing (RedPill/LiteLLM/Relace modality arrays/context metadata). Keep behavior identical to `crates/core/src/pricing.rs`; tests in `webapp/tests/test_core_units.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar, Mapping, Sequence

from .money import (
    BPS_PER_100_PCT,
    MoneyError,
    parse_price_per_million,
    parse_rate_per_token,
)

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_I128_MAX = (1 << 127) - 1


class PricingError(ValueError):
    """Pricing validation or overflow error."""


def _to_i128(value: int) -> int:
    if value < -_I128_MAX - 1 or value > _I128_MAX:
        raise PricingError("numeric overflow during pricing calculation")
    return value


def _to_i64(value: int) -> int:
    if value < _I64_MIN or value > _I64_MAX:
        raise PricingError("numeric overflow during pricing calculation")
    return value


@dataclass(frozen=True)
class TokenRates:
    """Per-token rates in nano-USD (``1 USD = 1_000_000_000 nano``)."""

    input_nano: int = 0
    output_nano: int = 0
    cached_input_nano: int = 0
    cache_write_nano: int = 0

    ZERO: ClassVar["TokenRates"]

    def is_zero(self) -> bool:
        return (
            self.input_nano == 0
            and self.output_nano == 0
            and self.cached_input_nano == 0
            and self.cache_write_nano == 0
        )

    def has_negative_margin_against(self, cost: "TokenRates") -> bool:
        """True if any bucket on ``self`` (selling price) is strictly lower than ``cost``."""
        return (
            self.input_nano < cost.input_nano
            or self.output_nano < cost.output_nano
            or self.cached_input_nano < cost.cached_input_nano
            or self.cache_write_nano < cost.cache_write_nano
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_nano": self.input_nano,
            "output_nano": self.output_nano,
            "cached_input_nano": self.cached_input_nano,
            "cache_write_nano": self.cache_write_nano,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "TokenRates":
        if not data:
            return cls.ZERO
        return cls(
            input_nano=int(data.get("input_nano", 0) or 0),
            output_nano=int(data.get("output_nano", 0) or 0),
            cached_input_nano=int(data.get("cached_input_nano", 0) or 0),
            cache_write_nano=int(data.get("cache_write_nano", 0) or 0),
        )


ZERO_RATES = TokenRates()
# Populate the class attribute without treating it as a dataclass field.
TokenRates.ZERO = ZERO_RATES  # type: ignore[misc]


class AutoPriceBasis(str, Enum):
    """Strategy for combining costs across multiple active upstream targets."""

    MAX = "max"
    WEIGHTED = "weighted"

    def as_str(self) -> str:
        return self.value

    @classmethod
    def parse(cls, s: str) -> "AutoPriceBasis | None":
        if not isinstance(s, str):
            return None
        value = s.strip()
        if value == "max":
            return cls.MAX
        if value == "weighted":
            return cls.WEIGHTED
        return None


@dataclass(frozen=True)
class TargetCostInput:
    """One active target's upstream cost and routing weight."""

    weight: int
    cost: TokenRates


@dataclass(frozen=True)
class AutoMarkupPolicy:
    """Combined percentage + fixed-point auto-markup policy."""

    markup_bps: int = 5_000
    fixed_nano: TokenRates = ZERO_RATES

    @classmethod
    def pct_only(cls, markup_bps: int) -> "AutoMarkupPolicy":
        return cls(markup_bps=markup_bps, fixed_nano=ZERO_RATES)

    def validate(self) -> None:
        if self.markup_bps < 0:
            raise PricingError(f"markup basis points cannot be negative: {self.markup_bps}")
        for value in (
            self.fixed_nano.input_nano,
            self.fixed_nano.output_nano,
            self.fixed_nano.cached_input_nano,
            self.fixed_nano.cache_write_nano,
        ):
            if value < 0:
                raise PricingError(f"fixed-point markup cannot be negative: {value} nano-USD")


class AutoMarkupKind(str, Enum):
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    SKIPPED_NO_TARGETS = "skipped_no_targets"
    SKIPPED_MISSING_UPSTREAM_COST = "skipped_missing_upstream_cost"


@dataclass(frozen=True)
class AutoMarkupDecision:
    """Outcome of auto-markup computation, mirroring Rust ``AutoMarkupDecision``."""

    kind: AutoMarkupKind
    rates: TokenRates | None = None

    @property
    def status(self) -> AutoMarkupKind:
        return self.kind

    @property
    def is_updated(self) -> bool:
        return self.kind is AutoMarkupKind.UPDATED

    @property
    def is_unchanged(self) -> bool:
        return self.kind is AutoMarkupKind.UNCHANGED

    @property
    def is_skipped(self) -> bool:
        return self.kind in (
            AutoMarkupKind.SKIPPED_NO_TARGETS,
            AutoMarkupKind.SKIPPED_MISSING_UPSTREAM_COST,
        )

    @property
    def is_applied(self) -> bool:
        return self.kind in (AutoMarkupKind.UPDATED, AutoMarkupKind.UNCHANGED)

    @property
    def updated_rates(self) -> TokenRates | None:
        return self.rates if self.is_applied else None

    @classmethod
    def updated(cls, rates: TokenRates) -> "AutoMarkupDecision":
        return cls(AutoMarkupKind.UPDATED, rates)

    @classmethod
    def unchanged(cls, rates: TokenRates) -> "AutoMarkupDecision":
        return cls(AutoMarkupKind.UNCHANGED, rates)

    @classmethod
    def skipped_no_targets(cls) -> "AutoMarkupDecision":
        return cls(AutoMarkupKind.SKIPPED_NO_TARGETS, None)

    @classmethod
    def skipped_missing_upstream_cost(cls) -> "AutoMarkupDecision":
        return cls(AutoMarkupKind.SKIPPED_MISSING_UPSTREAM_COST, None)


def apply_markup_bps(cost_nano: int, markup_bps: int) -> int:
    """Applies integer basis-point markup to one rate, rounded half-up."""
    if markup_bps < 0:
        raise PricingError(f"markup basis points cannot be negative: {markup_bps}")
    if cost_nano <= 0:
        return 0
    multiplier = BPS_PER_100_PCT + markup_bps
    numer = _to_i128(cost_nano) * _to_i128(multiplier)
    numer = _to_i128(numer + (BPS_PER_100_PCT // 2))
    marked_up = numer // BPS_PER_100_PCT
    return _to_i64(marked_up)


def apply_hybrid_markup_bucket(cost_nano: int, markup_bps: int, fixed_nano: int) -> int:
    """Applies percentage markup plus a fixed per-bucket nano-USD add-on."""
    if fixed_nano < 0:
        raise PricingError(f"fixed-point markup cannot be negative: {fixed_nano} nano-USD")
    pct_part = apply_markup_bps(cost_nano, markup_bps)
    return _to_i64(_to_i128(pct_part) + _to_i128(fixed_nano))


def apply_markup_policy_to_rates(base: TokenRates, policy: AutoMarkupPolicy) -> TokenRates:
    """Applies a full :class:`AutoMarkupPolicy` to all four token buckets."""
    policy.validate()
    return TokenRates(
        input_nano=apply_hybrid_markup_bucket(
            base.input_nano, policy.markup_bps, policy.fixed_nano.input_nano
        ),
        output_nano=apply_hybrid_markup_bucket(
            base.output_nano, policy.markup_bps, policy.fixed_nano.output_nano
        ),
        cached_input_nano=apply_hybrid_markup_bucket(
            base.cached_input_nano, policy.markup_bps, policy.fixed_nano.cached_input_nano
        ),
        cache_write_nano=apply_hybrid_markup_bucket(
            base.cache_write_nano, policy.markup_bps, policy.fixed_nano.cache_write_nano
        ),
    )


def apply_markup_to_rates(base: TokenRates, markup_bps: int) -> TokenRates:
    """Applies percentage markup (no fixed add-on) to all four buckets."""
    return apply_markup_policy_to_rates(base, AutoMarkupPolicy.pct_only(markup_bps))


def compute_auto_markup_rates(
    targets: Sequence[TargetCostInput],
    basis: AutoPriceBasis | str,
    policy: AutoMarkupPolicy,
    existing_sell: TokenRates | Mapping[str, Any] | None = None,
    allow_zero_free: bool = False,
) -> AutoMarkupDecision:
    """Computes new selling rates from active target costs using ``policy``."""
    policy.validate()

    if isinstance(basis, str) and not isinstance(basis, AutoPriceBasis):
        parsed_basis = AutoPriceBasis.parse(basis)
        if parsed_basis is None:
            raise PricingError(f"invalid auto price basis: {basis!r}")
        basis = parsed_basis
    elif not isinstance(basis, AutoPriceBasis):
        raise PricingError(f"invalid auto price basis: {basis!r}")

    active = [t for t in targets if t.weight > 0]
    if not active:
        return AutoMarkupDecision.skipped_no_targets()

    if basis is AutoPriceBasis.MAX:
        base = TokenRates(
            input_nano=max((max(t.cost.input_nano, 0) for t in active), default=0),
            output_nano=max((max(t.cost.output_nano, 0) for t in active), default=0),
            cached_input_nano=max((max(t.cost.cached_input_nano, 0) for t in active), default=0),
            cache_write_nano=max((max(t.cost.cache_write_nano, 0) for t in active), default=0),
        )
    else:
        total_w = _to_i128(sum(int(t.weight) for t in active))

        def weighted_bucket(attr: str) -> int:
            total = 0
            for t in active:
                cost_val = max(getattr(t.cost, attr), 0)
                total = _to_i128(total + _to_i128(cost_val * int(t.weight)))
            avg = _to_i128(total + total_w // 2) // total_w
            return _to_i64(avg)

        base = TokenRates(
            input_nano=weighted_bucket("input_nano"),
            output_nano=weighted_bucket("output_nano"),
            cached_input_nano=weighted_bucket("cached_input_nano"),
            cache_write_nano=weighted_bucket("cache_write_nano"),
        )

    if base.input_nano == 0 and base.output_nano == 0 and not allow_zero_free:
        return AutoMarkupDecision.skipped_missing_upstream_cost()

    computed = apply_markup_policy_to_rates(base, policy)
    if isinstance(existing_sell, Mapping):
        existing_sell = TokenRates.from_dict(existing_sell)
    if existing_sell == computed:
        return AutoMarkupDecision.unchanged(computed)
    return AutoMarkupDecision.updated(computed)


# ── Upstream `/models` response parsing ─────────────────────────────────────


@dataclass(frozen=True)
class UpstreamModelInfo:
    upstream_model_id: str
    display_name: str | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None
    reported_cost: TokenRates | None = None


def _value_as_i64(v: Any) -> int | None:
    """Mimics serde_json ``Value::as_i64``: only integers in i64 range."""
    if isinstance(v, bool):
        return None
    if not isinstance(v, int):
        return None
    if v < _I64_MIN or v > _I64_MAX:
        return None
    return v


def _json_number_string(v: Any) -> str | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        return repr(v)
    return None


def _json_val_to_rate_per_token(v: Any) -> int | None:
    if isinstance(v, str):
        try:
            return parse_rate_per_token(v)
        except MoneyError:
            return None
    number_str = _json_number_string(v)
    if number_str is not None:
        try:
            return parse_rate_per_token(number_str)
        except MoneyError:
            return None
    return None


def _json_val_to_rate_per_million(v: Any) -> int | None:
    if isinstance(v, str):
        try:
            return parse_price_per_million(v)
        except MoneyError:
            return None
    number_str = _json_number_string(v)
    if number_str is not None:
        try:
            return parse_price_per_million(number_str)
        except MoneyError:
            return None
    return None


def _first_rate(
    obj: Mapping[str, Any],
    keys: Sequence[str],
    parse_fn: Any,
) -> int | None:
    for key in keys:
        if key not in obj:
            continue
        val = obj[key]
        if val is None:
            continue
        rate = parse_fn(val)
        if rate is not None:
            return rate
    return None


def _extract_modality_array_rates(obj: Mapping[str, Any]) -> TokenRates | None:
    input_rate: int | None = None
    output_rate: int | None = None
    cached: int | None = None
    cache_write: int | None = None

    def record(old: int | None, rate: int) -> int:
        return rate if old is None else max(old, rate)

    def visit_modalities(key: str, is_output: bool) -> None:
        nonlocal input_rate, output_rate, cached, cache_write
        items = obj.get(key)
        if not isinstance(items, list):
            return
        for modality in items:
            if not isinstance(modality, dict):
                continue
            pricing = modality.get("pricing")
            if not isinstance(pricing, list):
                continue
            for entry in pricing:
                if not isinstance(entry, dict):
                    continue
                kind_val = entry.get("type")
                if not isinstance(kind_val, str):
                    continue
                kind = kind_val.lower()
                rate = _modality_pricing_entry_rate(entry)
                if rate is None:
                    continue
                if kind in ("prompt", "input") and not is_output:
                    input_rate = record(input_rate, rate)
                elif kind in ("completion", "output") and is_output:
                    output_rate = record(output_rate, rate)
                elif kind in (
                    "cached_prompt",
                    "cached_input",
                    "cache_read",
                    "input_cache_read",
                ):
                    cached = record(cached, rate)
                elif kind in ("cache_write", "cache_creation", "input_cache_write"):
                    cache_write = record(cache_write, rate)

    visit_modalities("input_modalities", False)
    visit_modalities("output_modalities", True)

    if input_rate is None and output_rate is None:
        return None
    return TokenRates(
        input_nano=input_rate if input_rate is not None else 0,
        output_nano=output_rate if output_rate is not None else 0,
        cached_input_nano=cached if cached is not None else 0,
        cache_write_nano=cache_write if cache_write is not None else 0,
    )


def _modality_pricing_entry_rate(entry: Mapping[str, Any]) -> int | None:
    if "cost_usd" not in entry:
        return None
    cost_val = entry.get("cost_usd")
    unit_val = entry.get("unit")
    unit = unit_val.lower() if isinstance(unit_val, str) else "token"
    per_million = unit in ("1m", "million", "per_million", "per_1m", "usd_per_1m")
    if per_million:
        return _json_val_to_rate_per_million(cost_val)
    return _json_val_to_rate_per_token(cost_val)


def extract_upstream_model_rates(item: Any) -> TokenRates | None:
    """Extracts ``TokenRates`` from an upstream model JSON object if pricing is reported."""
    if not isinstance(item, dict):
        return None
    obj: Mapping[str, Any] = item

    pricing = obj.get("pricing")
    if isinstance(pricing, dict):
        input_rate = _first_rate(
            pricing,
            ("prompt", "input", "input_cost_per_token"),
            _json_val_to_rate_per_token,
        )
        output_rate = _first_rate(
            pricing,
            ("completion", "output", "output_cost_per_token"),
            _json_val_to_rate_per_token,
        )
        cached = _first_rate(
            pricing,
            ("input_cache_read", "cached_input", "cache_read", "prompt_cache_read"),
            _json_val_to_rate_per_token,
        )
        cache_write = _first_rate(
            pricing,
            ("input_cache_write", "cache_write", "prompt_cache_write"),
            _json_val_to_rate_per_token,
        )
        if input_rate is not None or output_rate is not None:
            return TokenRates(
                input_nano=input_rate if input_rate is not None else 0,
                output_nano=output_rate if output_rate is not None else 0,
                cached_input_nano=cached if cached is not None else 0,
                cache_write_nano=cache_write if cache_write is not None else 0,
            )

    ppm = obj.get("pricing_per_million")
    if isinstance(ppm, dict):
        input_rate = _first_rate(
            ppm, ("prompt", "input"), _json_val_to_rate_per_million
        )
        output_rate = _first_rate(
            ppm, ("completion", "output"), _json_val_to_rate_per_million
        )
        cached = _first_rate(
            ppm,
            ("input_cache_read", "cached_input", "cache_read"),
            _json_val_to_rate_per_million,
        )
        cache_write = _first_rate(
            ppm,
            ("input_cache_write", "cache_write"),
            _json_val_to_rate_per_million,
        )
        if input_rate is not None or output_rate is not None:
            return TokenRates(
                input_nano=input_rate if input_rate is not None else 0,
                output_nano=output_rate if output_rate is not None else 0,
                cached_input_nano=cached if cached is not None else 0,
                cache_write_nano=cache_write if cache_write is not None else 0,
            )

    modality_rates = _extract_modality_array_rates(obj)
    if modality_rates is not None:
        return modality_rates

    flat_in = _first_rate(obj, ("input_cost_per_token",), _json_val_to_rate_per_token)
    flat_out = _first_rate(obj, ("output_cost_per_token",), _json_val_to_rate_per_token)
    if flat_in is not None or flat_out is not None:
        flat_cached = _first_rate(
            obj,
            ("cache_read_input_token_cost", "cached_input_cost_per_token"),
            _json_val_to_rate_per_token,
        )
        flat_write = _first_rate(
            obj,
            ("cache_creation_input_token_cost", "cache_write_cost_per_token"),
            _json_val_to_rate_per_token,
        )
        return TokenRates(
            input_nano=flat_in if flat_in is not None else 0,
            output_nano=flat_out if flat_out is not None else 0,
            cached_input_nano=flat_cached if flat_cached is not None else 0,
            cache_write_nano=flat_write if flat_write is not None else 0,
        )

    return None


def _extract_modality_context_length(obj: Mapping[str, Any]) -> int | None:
    items = obj.get("input_modalities")
    if not isinstance(items, list):
        return None
    values: list[int] = []
    for modality in items:
        if not isinstance(modality, dict):
            continue
        supported = modality.get("supported_inputs")
        if not isinstance(supported, dict):
            continue
        max_context = supported.get("max_context_length")
        if not isinstance(max_context, dict):
            continue
        value = _value_as_i64(max_context.get("value"))
        if value is not None and value > 0:
            values.append(value)
    return max(values) if values else None


def _extract_modality_max_output_length(obj: Mapping[str, Any]) -> int | None:
    items = obj.get("output_modalities")
    if not isinstance(items, list):
        return None
    values: list[int] = []
    for modality in items:
        if not isinstance(modality, dict):
            continue
        max_length = modality.get("max_length")
        if not isinstance(max_length, dict):
            continue
        value = _value_as_i64(max_length.get("value"))
        if value is not None and value > 0:
            values.append(value)
    return max(values) if values else None


def parse_upstream_models_payload(payload: Any) -> list[UpstreamModelInfo]:
    """Parses a ``GET {base_url}/models`` JSON payload (``{"data": [...]}`` or ``[...]``)."""
    items: list[Any] = []
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            items = data
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    out: list[UpstreamModelInfo] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        id_val = item.get("id")
        if not isinstance(id_val, str):
            continue
        upstream_id = id_val.strip()
        if not upstream_id:
            continue

        # Rust: obj.get("name").or_else(|| obj.get("display_name")).and_then(as_str)...
        if "name" in item:
            name_val = item.get("name")
        else:
            name_val = item.get("display_name")
        display_name: str | None = None
        if isinstance(name_val, str):
            stripped_name = name_val.strip()
            if stripped_name:
                display_name = stripped_name

        # Rust: .get("context_length").or_else(get("max_input_tokens"))
        if "context_length" in item:
            context_val = item.get("context_length")
        else:
            context_val = item.get("max_input_tokens")
        context_i = _value_as_i64(context_val)
        if context_i is not None and context_i > 0:
            context_length = context_i
        else:
            context_length = _extract_modality_context_length(item)

        # Rust chain across max_output_length / max_output_tokens / max_completion_tokens /
        # top_provider.max_completion_tokens, then positivity filter, then modality fallback.
        if "max_output_length" in item:
            max_out_val = item.get("max_output_length")
        elif "max_output_tokens" in item:
            max_out_val = item.get("max_output_tokens")
        elif "max_completion_tokens" in item:
            max_out_val = item.get("max_completion_tokens")
        else:
            top_provider = item.get("top_provider")
            max_out_val = (
                top_provider.get("max_completion_tokens")
                if isinstance(top_provider, dict)
                else None
            )
        max_out_i = _value_as_i64(max_out_val)
        if max_out_i is not None and max_out_i > 0:
            max_output_tokens = max_out_i
        else:
            max_output_tokens = _extract_modality_max_output_length(item)

        out.append(
            UpstreamModelInfo(
                upstream_model_id=upstream_id,
                display_name=display_name,
                context_length=context_length,
                max_output_tokens=max_output_tokens,
                reported_cost=extract_upstream_model_rates(item),
            )
        )
    return out
