"""Nano-USD integer money and basis-point helpers.

Port of ``crates/core/src/money.rs``. All monetary values are integer nano-USD:
``1 USD = 1_000_000_000 nano``. Per-token rates are exact integers, e.g.
``$0.14 / 1M tokens = 140 nano/token`` and ``$0.002 / 1M tokens = 2 nano/token``.

Invariants: integer arithmetic only (Python arbitrary precision int; Rust i64/i128); no floats for money, charges, balances or markups. Mirrors Rust vectors in `crates/core/src/money.rs`; unit tests live in `webapp/tests/test_core_units.py`.
"""

from __future__ import annotations

NANO_PER_USD = 1_000_000_000
BPS_PER_100_PCT = 10_000

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_I128_MIN = -(1 << 127)
_I128_MAX = (1 << 127) - 1
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1


class MoneyError(ValueError):
    """Invalid amount/price/markup, negative price, or integer overflow."""


def _is_ascii_digits(s: str) -> bool:
    return all("0" <= c <= "9" for c in s)


def _i64(value: int) -> int:
    if value < _I64_MIN or value > _I64_MAX:
        raise MoneyError("amount out of range")
    return value


def _parse_signed_i64_digits(s: str) -> int:
    if not s or not _is_ascii_digits(s):
        raise MoneyError("amount out of range")
    # Guard against pathologically long digit strings (and Python's int max-str-digits).
    if len(s) > 40:
        raise MoneyError("amount out of range")
    return int(s, 10)


def parse_usd_to_nano(input: str) -> int:
    """Parses a USD decimal string (``"12.50"``, ``"$0.002"``, ``"-3.5"``) into nano-USD.

    Supports up to 9 fractional digits. Underscores and a leading ``$`` are ignored;
    surrounding whitespace is trimmed.
    """
    trimmed = input.strip()
    raw = trimmed.lstrip("$").strip()
    cleaned = "".join(c for c in raw if c != "_")
    if not cleaned:
        raise MoneyError(f"invalid USD amount: {input!r}")

    if cleaned.startswith("-"):
        negative = True
        digits = cleaned[1:]
    else:
        negative = False
        digits = cleaned[1:] if cleaned.startswith("+") else cleaned

    if not digits or (digits.startswith(".") and len(digits) == 1):
        raise MoneyError(f"invalid USD amount: {input!r}")

    if "." in digits:
        whole_str, frac_str = digits.split(".", 1)
    else:
        whole_str, frac_str = digits, ""

    if (
        "." in frac_str
        or (whole_str and not _is_ascii_digits(whole_str))
        or not _is_ascii_digits(frac_str)
    ):
        raise MoneyError(f"invalid USD amount: {input!r}")
    if len(frac_str) > 9:
        raise MoneyError(f"invalid USD amount: {input!r}")
    if not whole_str and not frac_str:
        raise MoneyError(f"invalid USD amount: {input!r}")

    whole = _parse_signed_i64_digits(whole_str) if whole_str else 0
    frac = _parse_signed_i64_digits(frac_str) if frac_str else 0
    for _ in range(len(frac_str), 9):
        frac *= 10

    # Use Python's unbounded integers; enforce Rust's i64 result range at the end.
    value = whole * NANO_PER_USD + frac
    if negative:
        value = -value
    return _i64(value)


def parse_rate_per_token(usd_per_token: str) -> int:
    """Parses a non-negative USD-per-token string into nano-USD per token, half-up.

    Supports scientific notation (e.g. ``"1.4e-7"``, ``"2E-9"``).
    """
    trimmed = usd_per_token.strip().lstrip("$").strip()
    cleaned = "".join(c for c in trimmed if c != "_")
    if not cleaned:
        raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
    if cleaned.startswith("-"):
        raise MoneyError("price cannot be negative")
    digits_exp = cleaned[1:] if cleaned.startswith("+") else cleaned

    if "e" in digits_exp:
        mantissa, exp_str = digits_exp.split("e", 1)
    elif "E" in digits_exp:
        mantissa, exp_str = digits_exp.split("E", 1)
    else:
        mantissa, exp_str = digits_exp, None

    if exp_str is None:
        exp10 = 0
    else:
        # Rust `i32::from_str`: optional sign, ASCII digits only, must fit i32.
        if not exp_str:
            raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
        exp_digits = exp_str[1:] if exp_str[0] in "+-" else exp_str
        if not exp_digits or not _is_ascii_digits(exp_digits):
            raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
        if len(exp_digits) > 10:
            raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
        exp10 = int(exp_str, 10)
        if exp10 < _I32_MIN or exp10 > _I32_MAX:
            raise MoneyError(f"invalid USD amount: {usd_per_token!r}")

    if not mantissa or (mantissa.startswith(".") and len(mantissa) == 1):
        raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
    if "." in mantissa:
        whole_str, frac_str = mantissa.split(".", 1)
    else:
        whole_str, frac_str = mantissa, ""

    if (
        "." in frac_str
        or (whole_str and not _is_ascii_digits(whole_str))
        or not _is_ascii_digits(frac_str)
    ):
        raise MoneyError(f"invalid USD amount: {usd_per_token!r}")
    if not whole_str and not frac_str:
        raise MoneyError(f"invalid USD amount: {usd_per_token!r}")

    combined = whole_str + frac_str
    trimmed_digits = combined.lstrip("0")
    if not trimmed_digits:
        return 0
    if len(trimmed_digits) > 39:
        raise MoneyError("amount out of range")
    int_val = int(trimmed_digits, 10)
    if int_val > _I128_MAX:
        raise MoneyError("amount out of range")

    net_shift = 9 + exp10 - len(frac_str)
    if net_shift >= 0:
        if net_shift > 18:
            raise MoneyError("amount out of range")
        nano = int_val * (10**net_shift)
        if nano > _I128_MAX:
            raise MoneyError("amount out of range")
    else:
        down = -net_shift
        if down > 28:
            return 0
        divisor = 10**down
        adjusted = int_val + divisor // 2
        if adjusted > _I128_MAX:
            raise MoneyError("amount out of range")
        nano = adjusted // divisor

    return _i64(nano)


def format_nano_usd(nano: int) -> str:
    """Formats nano-USD as a plain USD decimal string without the leading ``$``.

    ``140`` -> ``"0.00000014"``, ``-500_000_000`` -> ``"-0.5"``.
    """
    neg = nano < 0
    abs_val = abs(nano)
    whole = abs_val // NANO_PER_USD
    frac = abs_val % NANO_PER_USD
    out = "-" if neg and abs_val != 0 else ""
    out += str(whole)
    if frac != 0:
        frac_str = f"{frac:09}".rstrip("0")
        out += "." + frac_str
    return out


def format_rate_per_token(nano_per_token: int) -> str:
    """Formats nano-USD/token as a RedPill-style USD-per-token string."""
    return format_nano_usd(nano_per_token)


def format_rate_per_million(nano_per_token: int) -> str:
    """Formats nano-USD/token as a trimmed USD-per-1M-tokens string.

    ``140`` -> ``"0.14"``, ``2`` -> ``"0.002"``, ``7500`` -> ``"7.5"``.
    """
    neg = nano_per_token < 0
    abs_val = abs(nano_per_token)
    whole = abs_val // 1_000
    frac = abs_val % 1_000
    out = "-" if neg and abs_val != 0 else ""
    out += str(whole)
    if frac != 0:
        frac_str = f"{frac:03}".rstrip("0")
        out += "." + frac_str
    return out


def parse_price_per_million(usd_per_million: str) -> int:
    """Converts USD per 1M tokens to nano-USD per token, half-up.

    ``"0.14"`` -> ``140``, ``"0.002"`` -> ``2``, ``"7.5"`` -> ``7500``.
    """
    nano_per_million = parse_usd_to_nano(usd_per_million)
    if nano_per_million < 0:
        raise MoneyError("price cannot be negative")
    per_token = (nano_per_million + 500_000) // 1_000_000
    return _i64(per_token)


def parse_percent_to_bps(input: str) -> int:
    """Parses a non-negative percentage string into integer basis points.

    ``"20"`` -> ``2000``, ``"12.5%"`` -> ``1250``, ``"0.25"`` -> ``25``.
    Supports up to 2 decimal places; caps at 1,000,000% (100,000,000 bps).
    """
    trimmed = input.strip().rstrip("%").strip()
    if not trimmed or trimmed.startswith("-"):
        raise MoneyError(f"invalid markup percentage: {input!r}")
    digits = trimmed[1:] if trimmed.startswith("+") else trimmed
    if not digits or (digits.startswith(".") and len(digits) == 1):
        raise MoneyError(f"invalid markup percentage: {input!r}")

    if "." in digits:
        whole_str, frac_str = digits.split(".", 1)
    else:
        whole_str, frac_str = digits, ""

    if (
        "." in frac_str
        or len(frac_str) > 2
        or (whole_str and not _is_ascii_digits(whole_str))
        or not _is_ascii_digits(frac_str)
    ):
        raise MoneyError(f"invalid markup percentage: {input!r}")

    if whole_str:
        if len(whole_str) > 19:
            raise MoneyError("amount out of range")
        whole = int(whole_str, 10)
        if whole > _I64_MAX:
            raise MoneyError("amount out of range")
    else:
        whole = 0
    frac = int(frac_str, 10) if frac_str else 0
    for _ in range(len(frac_str), 2):
        frac *= 10

    bps = whole * 100 + frac
    if bps > 100_000_000:
        raise MoneyError("amount out of range")
    return bps


def format_bps_as_percent(bps: int) -> str:
    """Formats basis points as a trimmed percentage number string (without ``%``).

    ``2000`` -> ``"20"``, ``1250`` -> ``"12.5"``, ``25`` -> ``"0.25"``.
    """
    neg = bps < 0
    abs_val = abs(bps)
    whole = abs_val // 100
    frac = abs_val % 100
    out = "-" if neg and abs_val != 0 else ""
    out += str(whole)
    if frac != 0:
        frac_str = f"{frac:02}".rstrip("0")
        out += "." + frac_str
    return out
