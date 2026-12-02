"""Slice 2 tests: deterministic candidate ledger, kill-switch, and ASI06 integrity."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from core.ledger import (
    LedgerDataError,
    LedgerTamperError,
    build_ledger_row,
    evaluate_kill_switch,
    normalize_ticker,
    screen_candidates,
    verify_ledger_integrity,
)
from core.schemas import CandidateLedger, LedgerRow


class _FakeSeries:
    """Minimal numeric series stand-in supporting tail/max and elementwise multiply."""

    def __init__(self, values: list[float]) -> None:
        self._values = values

    def tail(self, n: int) -> _FakeSeries:
        return _FakeSeries(self._values[-n:])

    def max(self) -> float:
        return max(self._values)

    def mean(self) -> float:
        return sum(self._values) / len(self._values)

    def __mul__(self, other: _FakeSeries) -> _FakeSeries:
        return _FakeSeries([a * b for a, b in zip(self._values, other._values, strict=True)])


class _FakeHistory:
    """Minimal pandas-like history frame stand-in for offline yfinance tests."""

    def __init__(self, closes: list[float], volumes: list[float], highs: list[float]) -> None:
        self._data = {
            "Close": _FakeSeries(closes),
            "Volume": _FakeSeries(volumes),
            "High": _FakeSeries(highs),
        }
        self.empty = len(closes) == 0

    def __getitem__(self, key: str) -> _FakeSeries:
        return self._data[key]


class _FakeTicker:
    """Offline stand-in for yfinance.Ticker."""

    def __init__(
        self,
        *,
        info: dict[str, Any],
        closes: list[float],
        volumes: list[float],
        highs: list[float],
    ) -> None:
        self.info = info
        self._history = _FakeHistory(closes, volumes, highs)

    def history(self, period: str = "1y") -> _FakeHistory:
        assert period == "1y"
        return self._history


def _nse_ticker_factory() -> Any:
    """Return a factory yielding a realistic passing NSE compounder and a patchy ticker."""
    fixtures: dict[str, _FakeTicker] = {
        "ASIANPAINT.NS": _FakeTicker(
            info={
                "currency": "INR",
                "sector": "Basic Materials",
                "marketCap": 250_000 * 10_000_000,  # 250,000 Cr
                "trailingPE": 52.0,
                "currentPrice": 2600.0,
                "fiftyTwoWeekHigh": 3250.0,  # 20% drawdown
                "enterpriseValue": 255_000 * 10_000_000,
                "ebit": 5_100 * 10_000_000,  # 2.00% EBIT/EV yield
                "totalDebt": 1_200 * 10_000_000,
                "totalStockholderEquity": 18_000 * 10_000_000,
                "totalCash": 3_000 * 10_000_000,
                "operatingCashflow": 4_200 * 10_000_000,
                "netIncomeToCommon": 4_800 * 10_000_000,  # CFO/PAT = 0.875
                "effectiveTaxRate": 0.25,
            },
            closes=[2600.0] * 25,
            volumes=[150_000.0] * 25,  # 39 Cr/day ADTV
            highs=[3250.0] * 25,
        ),
        "AAPL": _FakeTicker(
            info={
                "currency": "USD",
                "sector": "Technology",
                "marketCap": 3_000_000 * 1_000_000,  # 3,000,000 USD M
                "trailingPE": 32.0,
                "currentPrice": 180.0,
                "fiftyTwoWeekHigh": 225.0,  # 20% drawdown
                "enterpriseValue": 3_050_000 * 1_000_000,
                "ebit": 122_000 * 1_000_000,  # 4.00% EBIT/EV yield
                "totalDebt": 100_000 * 1_000_000,
                "totalStockholderEquity": 65_000 * 1_000_000,
                "totalCash": 60_000 * 1_000_000,
                "operatingCashflow": 110_000 * 1_000_000,
                "netIncomeToCommon": 100_000 * 1_000_000,
                "effectiveTaxRate": 0.16,
            },
            closes=[180.0] * 25,
            volumes=[50_000_000.0] * 25,  # 9,000 USD M/day
            highs=[225.0] * 25,
        ),
        "PATCHY.NS": _FakeTicker(
            info={
                "currency": "INR",
                "sector": "Industrials",
                "marketCap": 1_500 * 10_000_000,
                "trailingPE": 25.0,
                "currentPrice": 500.0,
                "fiftyTwoWeekHigh": 600.0,
                "enterpriseValue": 1_600 * 10_000_000,
                "ebit": None,  # Patchy filing: missing EBIT
                "returnOnEquity": 0.18,
                "totalDebt": 200 * 10_000_000,
                "totalStockholderEquity": 800 * 10_000_000,
                "operatingCashflow": 80 * 10_000_000,
                "netIncomeToCommon": 100 * 10_000_000,
            },
            closes=[500.0] * 25,
            volumes=[100_000.0] * 25,  # 5 Cr/day
            highs=[600.0] * 25,
        ),
        "HDFCBANK.NS": _FakeTicker(
            info={
                "currency": "INR",
                "sector": "Financial Services",
                "marketCap": 1_200_000 * 10_000_000,
                "trailingPE": 18.0,
                "currentPrice": 1500.0,
                "fiftyTwoWeekHigh": 1800.0,
                "enterpriseValue": 1_200_000 * 10_000_000,
                "ebit": 70_000 * 10_000_000,
                "totalDebt": 100_000 * 10_000_000,
                "totalStockholderEquity": 400_000 * 10_000_000,
                "totalCash": 50_000 * 10_000_000,
                "operatingCashflow": 60_000 * 10_000_000,
                "netIncomeToCommon": 65_000 * 10_000_000,
                "effectiveTaxRate": 0.25,
            },
            closes=[1500.0] * 25,
            volumes=[10_000_000.0] * 25,
            highs=[1800.0] * 25,
        ),
        "BROKEN.NS": _FakeTicker(
            info={"currency": "INR", "sector": "Industrials"},
            closes=[],
            volumes=[],
            highs=[],
        ),
    }

    def _factory(symbol: str) -> _FakeTicker:
        return fixtures[symbol]

    return _factory


def _sealed_row(**overrides: Any) -> LedgerRow:
    base: dict[str, Any] = {
        "ticker": "TEST.NS",
        "currency": "INR",
        "mcap_cr": Decimal("700"),
        "trailing_pe": Decimal("40"),
        "roic_pct": Decimal("12"),
        "cfo_to_pat": Decimal("0.40"),
        "debt_to_equity": Decimal("1.20"),
        "adtv_20d_cr": Decimal("2"),
        "drawdown_52w_pct": Decimal("5"),
        "ebit_ev_yield_pct": Decimal("1.2"),
        "as_of": datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    }
    base.update(overrides)
    row = LedgerRow(**base)
    return row.model_copy(update={"sha256": row.compute_digest()})


def test_build_ledger_row_from_mock_yfinance_nse_and_us() -> None:
    factory = _nse_ticker_factory()
    fixed_time = datetime(2026, 2, 1, 9, 30, tzinfo=UTC)

    nse_row = build_ledger_row("ASIANPAINT.NS", ticker_factory=factory, as_of=fixed_time)
    assert nse_row.currency == "INR"
    assert nse_row.mcap_cr == Decimal("250000")
    assert nse_row.adtv_20d_cr == Decimal("39")
    assert nse_row.drawdown_52w_pct == Decimal("20")
    assert nse_row.ebit_ev_yield_pct == Decimal("2")
    assert nse_row.verify_digest() is True

    us_row = build_ledger_row("AAPL", ticker_factory=factory, as_of=fixed_time)
    assert us_row.currency == "USD"
    assert us_row.mcap_cr == Decimal("3000000")
    assert us_row.adtv_20d_cr == Decimal("9000")
    assert us_row.verify_digest() is True

    with pytest.raises(ValidationError):
        nse_row.mcap_cr = Decimal("1")


def test_dislocated_quality_kill_switch_accepts_boundary_passing_row() -> None:
    row = _sealed_row()
    result = evaluate_kill_switch(row, preset="dislocated_quality", sector="Industrials")
    assert result.passed is True
    assert result.reasons == []


@pytest.mark.parametrize(
    ("overrides", "sector"),
    [
        ({"ebit_ev_yield_pct": None}, "Industrials"),
        ({"drawdown_52w_pct": None}, "Industrials"),
        ({}, "Financial Services"),
        ({"mcap_cr": Decimal("699.99")}, "Industrials"),
        ({"currency": "USD", "mcap_cr": Decimal("99.99")}, "Technology"),
        ({"adtv_20d_cr": Decimal("1.99")}, "Industrials"),
        ({"currency": "USD", "mcap_cr": Decimal("150"), "adtv_20d_cr": Decimal("0.49")}, "Tech"),
        ({"roic_pct": Decimal("11.99")}, "Industrials"),
        ({"cfo_to_pat": Decimal("0.39")}, "Industrials"),
        ({"debt_to_equity": Decimal("1.21")}, "Industrials"),
        ({"trailing_pe": Decimal("0")}, "Industrials"),
        ({"trailing_pe": Decimal("100.01")}, "Industrials"),
        ({"drawdown_52w_pct": Decimal("4.99")}, "Industrials"),
        ({"ebit_ev_yield_pct": Decimal("1.19")}, "Industrials"),
    ],
)
def test_dislocated_quality_kill_switch_fails_closed(
    overrides: dict[str, Any],
    sector: str,
) -> None:
    row = _sealed_row(**overrides)
    result = evaluate_kill_switch(row, preset="dislocated_quality", sector=sector)
    assert result.passed is False
    assert len(result.reasons) >= 1


def test_non_dislocated_presets_skip_kill_switch_and_allow_nullable_metrics() -> None:
    factory = _nse_ticker_factory()
    ledger = screen_candidates(
        ["PATCHY.NS"],
        preset="policy_import_substitution",
        ticker_factory=factory,
    )
    assert len(ledger.rows) == 1
    assert ledger.rows[0].ticker == "PATCHY.NS"
    assert ledger.rows[0].ebit_ev_yield_pct is None
    assert ledger.rejected == {}

    supply_row = _sealed_row(
        ebit_ev_yield_pct=None,
        drawdown_52w_pct=None,
        roic_pct=Decimal("6"),
        cfo_to_pat=Decimal("0.10"),
    )
    res = evaluate_kill_switch(supply_row, preset="supply_chain", sector="Financial Services")
    assert res.passed is True


def test_screen_candidates_rejects_patchy_ebit_financial_and_broken_tickers() -> None:
    factory = _nse_ticker_factory()
    ledger = screen_candidates(
        ["ASIANPAINT.NS", "PATCHY.NS", "HDFCBANK.NS", "BROKEN.NS"],
        preset="dislocated_quality",
        ticker_factory=factory,
    )
    assert [row.ticker for row in ledger.rows] == ["ASIANPAINT.NS"]
    assert set(ledger.rejected.keys()) == {"PATCHY.NS", "HDFCBANK.NS", "BROKEN.NS"}
    assert ledger.verify_all() is True


def test_build_ledger_row_rejects_nan_and_missing_core_fields() -> None:
    def _nan_factory(_sym: str) -> _FakeTicker:
        return _FakeTicker(
            info={
                "currency": "INR",
                "sector": "Industrials",
                "marketCap": float("nan"),
                "trailingPE": 20.0,
            },
            closes=[100.0] * 25,
            volumes=[10_000.0] * 25,
            highs=[120.0] * 25,
        )

    with pytest.raises(LedgerDataError):
        build_ledger_row("NAN.NS", ticker_factory=_nan_factory)


def test_asi06_tamper_hash_or_missing_digest_aborts_verification() -> None:
    row = _sealed_row()
    verify_ledger_integrity(row)

    unsealed = row.model_copy(update={"sha256": None})
    with pytest.raises(LedgerTamperError):
        verify_ledger_integrity(unsealed)

    tampered = row.model_copy(update={"roic_pct": Decimal("99.00")})
    with pytest.raises(LedgerTamperError):
        verify_ledger_integrity(tampered)

    with pytest.raises(ValidationError):
        CandidateLedger(preset="dislocated_quality", rows=[tampered])

    ledger = CandidateLedger(preset="dislocated_quality", rows=[row])
    object.__setattr__(ledger.rows[0], "mcap_cr", Decimal("999999"))
    assert ledger.verify_all() is False
    with pytest.raises(LedgerTamperError):
        verify_ledger_integrity(ledger)


def test_normalize_ticker_handles_indian_prefixes_and_rejects_empty() -> None:
    assert normalize_ticker("nse:suryarosni") == "SURYAROSNI.NS"
    assert normalize_ticker("NSEI:POLYCAB") == "POLYCAB.NS"
    assert normalize_ticker("bse:500480") == "500480.BO"
    assert normalize_ticker("AAPL") == "AAPL"
    assert normalize_ticker("tcs.ns") == "TCS.NS"
    for bad in ("", "   ", "NSE:", "BSE: "):
        with pytest.raises(LedgerDataError):
            normalize_ticker(bad)


def test_screen_candidates_normalizes_prefixes_and_falls_back_for_bare_indian_tickers() -> None:
    base = _nse_ticker_factory()

    def _safe_factory(symbol: str) -> Any:
        try:
            return base(symbol)
        except KeyError:
            return _FakeTicker(info={}, closes=[], volumes=[], highs=[])

    ledger = screen_candidates(
        ["NSE:ASIANPAINT", "ASIANPAINT", "AAPL", "NSE:", "UNKNOWN999"],
        preset="supply_chain",
        ticker_factory=_safe_factory,
    )
    assert [row.ticker for row in ledger.rows] == ["ASIANPAINT.NS", "AAPL"]
    assert "NSE:" in ledger.rejected
    assert "UNKNOWN999" in ledger.rejected
    assert ledger.verify_all() is True


class _FakeEbitSeries:
    def __init__(self, values: list[float]) -> None:
        self._values = values
        self.empty = len(values) == 0

    def dropna(self) -> _FakeEbitSeries:
        return _FakeEbitSeries([v for v in self._values if v is not None])

    @property
    def iloc(self) -> list[float]:
        return self._values


class _FakeLoc:
    def __init__(self, row: _FakeEbitSeries) -> None:
        self._row = row

    def __getitem__(self, key: str) -> _FakeEbitSeries:
        assert key == "EBIT"
        return self._row


class _FakeIncomeStmt:
    def __init__(self, values: list[float]) -> None:
        self.index = ["EBIT"]
        self.empty = False
        self.loc = _FakeLoc(_FakeEbitSeries(values))


def test_income_stmt_ebit_fallback_and_currency_guard() -> None:
    base = _nse_ticker_factory()("ASIANPAINT.NS")
    info_inr = {**base.info, "ebit": None, "operatingIncome": None, "financialCurrency": "INR"}
    t_inr = _FakeTicker(
        info=info_inr,
        closes=base._history._data["Close"]._values,
        volumes=base._history._data["Volume"]._values,
        highs=base._history._data["High"]._values,
    )
    t_inr.income_stmt = _FakeIncomeStmt([5_100 * 10_000_000.0])  # type: ignore[attr-defined]
    row_inr = build_ledger_row("ASIANPAINT.NS", ticker_factory=lambda _s: t_inr)
    assert row_inr.ebit_ev_yield_pct == Decimal("2")

    info_usd = {**info_inr, "financialCurrency": "USD", "returnOnEquity": 0.20}
    t_usd = _FakeTicker(
        info=info_usd,
        closes=base._history._data["Close"]._values,
        volumes=base._history._data["Volume"]._values,
        highs=base._history._data["High"]._values,
    )
    t_usd.income_stmt = _FakeIncomeStmt([5_100.0])  # type: ignore[attr-defined]
    row_usd = build_ledger_row("ASIANPAINT.NS", ticker_factory=lambda _s: t_usd)
    assert row_usd.ebit_ev_yield_pct is None
