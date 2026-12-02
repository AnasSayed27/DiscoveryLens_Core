"""Deterministic financial candidate ledger, kill-switch gate, and ASI06 integrity checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

import yfinance as yf  # type: ignore[import-untyped]
from pydantic import ValidationError

from core.presets import get_preset
from core.schemas import CandidateLedger, KillSwitchResult, LedgerRow, PresetId

Currency = Literal["INR", "USD"]
_INR_CRORE = Decimal("10000000")
_USD_MILLION = Decimal("1000000")
_QUANT_DEC = Decimal("0.0001")
_DEFAULT_TAX_RATE = Decimal("0.25")
_FINANCIAL_KEYWORDS = ("financial", "bank", "insurance", "nbfc", "lending", "credit")
_EXCHANGE_SUFFIX = {"NSE": ".NS", "NSEI": ".NS", "BSE": ".BO", "BOM": ".BO"}


class LedgerDataError(ValueError):
    """Raised when required yfinance financial metrics are missing or invalid."""


class LedgerTamperError(ValueError):
    """Raised when LedgerRow or CandidateLedger SHA-256 integrity verification fails."""


@dataclass(frozen=True)
class KillSwitchThresholds:
    """Relaxed numeric gates enforced fail-closed for dislocated_quality."""

    min_mcap_inr_cr: Decimal = Decimal("700")
    min_mcap_usd_m: Decimal = Decimal("100")
    min_adtv_inr_cr: Decimal = Decimal("2")
    min_adtv_usd_m: Decimal = Decimal("0.5")
    min_roic_pct: Decimal = Decimal("12")
    min_cfo_to_pat: Decimal = Decimal("0.40")
    max_debt_to_equity: Decimal = Decimal("1.20")
    max_trailing_pe: Decimal = Decimal("100")
    min_drawdown_52w_pct: Decimal = Decimal("5")
    min_ebit_ev_yield_pct: Decimal = Decimal("1.2")


DISLOCATED_QUALITY_THRESHOLDS = KillSwitchThresholds()


def _to_dec(value: Any, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise LedgerDataError(f"Missing or boolean value for {field}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise LedgerDataError(f"Invalid numeric value for {field}") from exc
    if not dec.is_finite():
        raise LedgerDataError(f"Non-finite numeric value for {field}")
    return dec


def _opt_dec(value: Any, field: str) -> Decimal | None:
    return None if value is None else _to_dec(value, field)


def _q(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_DEC, rounding=ROUND_HALF_UP).normalize()


def _resolve_currency(symbol: str, info: Mapping[str, Any]) -> tuple[Currency, Decimal]:
    raw_cur = str(info.get("currency") or "").strip().upper()
    if symbol.endswith((".NS", ".BO")) or raw_cur == "INR":
        if raw_cur and raw_cur != "INR":
            raise LedgerDataError(f"Currency mismatch for Indian ticker {symbol}: {raw_cur}")
        return "INR", _INR_CRORE
    if raw_cur in ("", "USD"):
        return "USD", _USD_MILLION
    raise LedgerDataError(f"Unsupported currency {raw_cur} for {symbol}")


def _compute_adtv(ticker_obj: Any, unit_divisor: Decimal, symbol: str) -> Decimal:
    hist = ticker_obj.history(period="1y")
    if hist is None or getattr(hist, "empty", True):
        raise LedgerDataError(f"Empty price history for {symbol}")
    mean_val = _to_dec((hist["Close"].tail(20) * hist["Volume"].tail(20)).mean(), "adtv")
    if mean_val < 0:
        raise LedgerDataError(f"Negative ADTV for {symbol}")
    return _q(mean_val / unit_divisor)


def _compute_debt_to_equity(info: Mapping[str, Any]) -> Decimal:
    debt = _opt_dec(info.get("totalDebt"), "totalDebt")
    equity = _opt_dec(info.get("totalStockholderEquity"), "totalStockholderEquity")
    if debt is not None and equity is not None and equity > 0:
        return _q(debt / equity)
    if (dte := _opt_dec(info.get("debtToEquity"), "debtToEquity")) is not None and dte >= 0:
        return _q(dte / Decimal("100"))
    raise LedgerDataError("Missing Debt/Equity data")


def _compute_roic(info: Mapping[str, Any], ebit: Decimal | None) -> Decimal:
    equity = _opt_dec(info.get("totalStockholderEquity"), "totalStockholderEquity")
    debt = _opt_dec(info.get("totalDebt"), "totalDebt") or Decimal("0")
    cash = _opt_dec(info.get("totalCash"), "totalCash") or Decimal("0")
    if ebit is not None and equity is not None:
        inv = equity + debt - cash if (equity + debt - cash) > 0 else equity + debt
        if inv > 0:
            tr = _opt_dec(info.get("effectiveTaxRate"), "effectiveTaxRate")
            tax = tr if (tr is not None and 0 <= tr <= 1) else _DEFAULT_TAX_RATE
            return _q((ebit * (Decimal("1") - tax) / inv) * Decimal("100"))
    if (roe := _opt_dec(info.get("returnOnEquity"), "returnOnEquity")) is not None:
        return _q(roe * Decimal("100"))
    raise LedgerDataError("Missing ROIC/ROE inputs")


def _fallback_ebit(obj: Any, info: Mapping[str, Any], currency: Currency) -> Decimal | None:
    fin_cur = str(info.get("financialCurrency") or "").strip().upper()
    if fin_cur and fin_cur != currency:
        return None
    inc = getattr(obj, "income_stmt", None)
    if inc is None or getattr(inc, "empty", True) or "EBIT" not in getattr(inc, "index", ()):
        return None
    series = inc.loc["EBIT"].dropna()
    return _opt_dec(series.iloc[0], "ebit") if not series.empty else None


def _build_from_ticker(symbol: str, obj: Any, as_of: datetime) -> tuple[LedgerRow, str | None]:
    info = getattr(obj, "info", None)
    if not isinstance(info, Mapping) or not info:
        raise LedgerDataError(f"Missing yfinance info for {symbol}")
    currency, divisor = _resolve_currency(symbol, info)
    g = info.get
    cfo = _to_dec(g("operatingCashflow"), "operatingCashflow")
    pat = _to_dec(g("netIncomeToCommon"), "netIncomeToCommon")
    if pat == 0:
        raise LedgerDataError(f"Zero net income for {symbol}")
    ebit_raw = g("ebit") if g("ebit") is not None else g("operatingIncome")
    ebit = _opt_dec(ebit_raw, "ebit") or _fallback_ebit(obj, info, currency)
    price = _opt_dec(g("currentPrice") or g("regularMarketPrice"), "price")
    high_52w = _opt_dec(g("fiftyTwoWeekHigh"), "fiftyTwoWeekHigh")
    dd = _q(max(Decimal("0"), ((high_52w - price) / high_52w) * Decimal("100"))) if (
        price and high_52w and high_52w > 0 and price > 0) else None
    ev = _opt_dec(g("enterpriseValue"), "enterpriseValue")
    ey = _q((ebit / ev) * Decimal("100")) if (ebit is not None and ev and ev > 0) else None
    row = LedgerRow(
        ticker=symbol, currency=currency, drawdown_52w_pct=dd, ebit_ev_yield_pct=ey,
        mcap_cr=_q(_to_dec(g("marketCap"), "marketCap") / divisor),
        trailing_pe=_q(_to_dec(g("trailingPE"), "trailingPE")),
        roic_pct=_compute_roic(info, ebit), cfo_to_pat=_q(cfo / pat),
        debt_to_equity=_compute_debt_to_equity(info),
        adtv_20d_cr=_compute_adtv(obj, divisor, symbol), as_of=as_of,
    )
    sector = str(info["sector"]).strip() if info.get("sector") is not None else None
    return row.model_copy(update={"sha256": row.compute_digest()}), sector


def normalize_ticker(raw: str) -> str:
    """Normalize NSE:/BSE: exchange prefixes into Yahoo Finance ticker suffixes."""
    symbol = raw.strip().upper()
    if ":" in symbol:
        prefix, _, code = symbol.partition(":")
        code = code.strip()
        if prefix in _EXCHANGE_SUFFIX:
            if not code:
                raise LedgerDataError(f"Empty ticker symbol after prefix {prefix}:")
            sfx = _EXCHANGE_SUFFIX[prefix]
            return code if code.endswith((".NS", ".BO")) else f"{code}{sfx}"
    if not symbol:
        raise LedgerDataError("Ticker symbol must not be empty")
    return symbol


def _resolve_ticker(
    symbol: str, factory: Callable[[str], Any], stamp: datetime
) -> tuple[LedgerRow, str | None]:
    cands = (symbol, f"{symbol}.NS", f"{symbol}.BO") if "." not in symbol else (symbol,)
    last_exc: Exception = LedgerDataError(f"Unable to resolve {symbol}")
    for cand in cands:
        try:
            return _build_from_ticker(cand, factory(cand), stamp)
        except (LedgerDataError, ValidationError) as exc:
            last_exc = exc
    raise last_exc


def build_ledger_row(
    ticker: str, *, ticker_factory: Callable[[str], Any] | None = None,
    as_of: datetime | None = None,
) -> LedgerRow:
    """Fetch yfinance data for ticker and return a SHA-256 sealed frozen LedgerRow."""
    row, _ = _resolve_ticker(
        normalize_ticker(ticker), ticker_factory or yf.Ticker, as_of or datetime.now(UTC)
    )
    return row


def evaluate_kill_switch(
    row: LedgerRow, *, preset: PresetId, sector: str | None = None
) -> KillSwitchResult:
    """Apply fail-closed quantitative kill-switch only for dislocated_quality."""
    if not get_preset(preset).require_dislocation:
        return KillSwitchResult(ticker=row.ticker, passed=True, reasons=[])
    t, reasons = DISLOCATED_QUALITY_THRESHOLDS, []
    if sector and any(kw in sector.lower() for kw in _FINANCIAL_KEYWORDS):
        reasons.append(f"excluded financial sector ({sector})")
    min_mcap = t.min_mcap_inr_cr if row.currency == "INR" else t.min_mcap_usd_m
    min_adtv = t.min_adtv_inr_cr if row.currency == "INR" else t.min_adtv_usd_m
    for name, val, floor in (
        ("mcap_cr", row.mcap_cr, min_mcap), ("cfo_to_pat", row.cfo_to_pat, t.min_cfo_to_pat),
        ("adtv_20d_cr", row.adtv_20d_cr, min_adtv), ("roic_pct", row.roic_pct, t.min_roic_pct),
        ("drawdown_52w_pct", row.drawdown_52w_pct, t.min_drawdown_52w_pct),
        ("ebit_ev_yield_pct", row.ebit_ev_yield_pct, t.min_ebit_ev_yield_pct),
    ):
        if val is None or val < floor:
            reasons.append(f"{name} is None" if val is None else f"{name} {val} < {floor}")
    if row.debt_to_equity > t.max_debt_to_equity:
        reasons.append(f"debt_to_equity {row.debt_to_equity} > {t.max_debt_to_equity}")
    if row.trailing_pe <= 0 or row.trailing_pe > t.max_trailing_pe:
        reasons.append(f"trailing_pe {row.trailing_pe} out of (0, {t.max_trailing_pe}]")
    return KillSwitchResult(ticker=row.ticker, passed=(not reasons), reasons=reasons)


def screen_candidates(
    tickers: Sequence[str], *, preset: PresetId,
    ticker_factory: Callable[[str], Any] | None = None, as_of: datetime | None = None,
) -> CandidateLedger:
    """Build sealed CandidateLedger across tickers, gating dislocated_quality fail-closed."""
    cfg, factory = get_preset(preset), ticker_factory or yf.Ticker
    stamp, rows, rejected, seen = as_of or datetime.now(UTC), [], {}, set()
    for raw in tickers:
        key = raw.strip().upper()
        if not key or key in seen:
            continue
        try:
            symbol = normalize_ticker(raw)
            if symbol in seen:
                continue
            seen.add(symbol)
            row, sector = _resolve_ticker(symbol, factory, stamp)
        except (LedgerDataError, ValidationError) as exc:
            rejected[key] = str(exc)
            continue
        if row.ticker in seen and row.ticker != symbol:
            continue
        seen.add(row.ticker)
        if cfg.require_dislocation:
            verdict = evaluate_kill_switch(row, preset=preset, sector=sector)
            if not verdict.passed:
                rejected[row.ticker] = "; ".join(verdict.reasons)
                continue
        rows.append(row)
    return CandidateLedger(preset=preset, rows=rows, rejected=rejected)


def verify_ledger_integrity(target: LedgerRow | CandidateLedger) -> None:
    """Verify SHA-256 digests on a LedgerRow or CandidateLedger before Stage 3."""
    for row in ([target] if isinstance(target, LedgerRow) else target.rows):
        if not row.verify_digest():
            raise LedgerTamperError(f"SHA-256 verification failed for {row.ticker}")
