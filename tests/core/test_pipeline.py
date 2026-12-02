"""Slice 4 tests: 3-stage isolated agent pipeline (Fast, Standard, and Vault gears)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, HttpUrl, ValidationError

from core.config import Settings, load_settings
from core.ledger import LedgerTamperError
from core.llm import GuardedGeminiClient
from core.pipeline import (
    PipelineError,
    run_pipeline,
    run_stage3_synthesize,
)
from core.presets import PRESETS
from core.schemas import (
    CandidateLedger,
    DiscoveryBrief,
    EvidencePack,
    LedgerRow,
    PipelineEvent,
    RiskVerdict,
    SearchQueryPlan,
    SourceSnippet,
    Stage1Extraction,
    SynthesisDraft,
    TypedFact,
)


def _test_settings() -> Settings:
    return load_settings(
        env={
            "GEMINI_API_KEY": "gem-test-key",
            "TAVILY_API_KEY": "tav-test-key",
            "DISCOVERY_API_KEY": "disc-test-key",
            "AI_MODEL": "gemini-2.5-flash",
            "Backup_MODEL": "gemini-2.5-flash-lite",
        },
        dotenv_path=None,
    )


class _FakeSeries:
    """Minimal pandas Series stand-in for offline yfinance metrics."""

    def __init__(self, values: list[float]) -> None:
        self._values = values

    def tail(self, n: int) -> _FakeSeries:
        return _FakeSeries(self._values[-n:])

    def mean(self) -> float:
        return sum(self._values) / len(self._values)

    def __mul__(self, other: _FakeSeries) -> _FakeSeries:
        return _FakeSeries([a * b for a, b in zip(self._values, other._values, strict=True)])


class _FakeHistory:
    """Minimal pandas DataFrame stand-in for offline yfinance history."""

    def __init__(self, closes: list[float], volumes: list[float]) -> None:
        self._data = {"Close": _FakeSeries(closes), "Volume": _FakeSeries(volumes)}
        self.empty = len(closes) == 0

    def __getitem__(self, key: str) -> _FakeSeries:
        return self._data[key]


class _FakeTicker:
    """Offline yfinance.Ticker stand-in."""

    def __init__(self, info: dict[str, Any], closes: list[float], volumes: list[float]) -> None:
        self.info = info
        self._history = _FakeHistory(closes, volumes)

    def history(self, period: str = "1y") -> _FakeHistory:
        assert period == "1y"
        return self._history


def _healthy_info(*, price: float = 80.0, high: float = 100.0) -> dict[str, Any]:
    return {
        "currency": "INR",
        "sector": "Industrials",
        "marketCap": 25_000_000_000,
        "trailingPE": 22.0,
        "ebit": 1_500_000_000,
        "enterpriseValue": 24_000_000_000,
        "operatingCashflow": 1_200_000_000,
        "netIncomeToCommon": 1_000_000_000,
        "totalDebt": 500_000_000,
        "totalStockholderEquity": 5_000_000_000,
        "totalCash": 400_000_000,
        "effectiveTaxRate": 0.25,
        "currentPrice": price,
        "fiftyTwoWeekHigh": high,
    }


def _ticker_factory(mapping: dict[str, _FakeTicker]) -> Callable[[str], Any]:
    def _factory(symbol: str) -> Any:
        if symbol not in mapping:
            return _FakeTicker({}, [], [])
        return mapping[symbol]

    return _factory


def _sealed_row(ticker: str = "TEST.NS") -> LedgerRow:
    row = LedgerRow(
        ticker=ticker,
        currency="INR",
        mcap_cr=Decimal("2500"),
        trailing_pe=Decimal("28.4"),
        roic_pct=Decimal("42.1"),
        cfo_to_pat=Decimal("1.2"),
        debt_to_equity=Decimal("0.1"),
        adtv_20d_cr=Decimal("10"),
        drawdown_52w_pct=Decimal("20"),
        ebit_ev_yield_pct=Decimal("6.25"),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    return row.model_copy(update={"sha256": row.compute_digest()})


def _evidence_pack(
    ticker: str = "TEST.NS",
    *,
    snippet_quote: str = "Capacity expansion commissioned for export orders.",
) -> EvidencePack:
    return EvidencePack(
        ticker=ticker,
        preset="supply_chain",
        facts=[
            TypedFact(
                fact_type="capacity",
                claim="Commissioned brownfield expansion ahead of FY27 export ramp.",
                source_url=HttpUrl("https://example.com/filing"),
            )
        ],
        snippets=[
            SourceSnippet(url=HttpUrl("https://example.com/filing"), quote=snippet_quote),
        ],
    )


def test_slice4_schemas_and_preset_guidance_contracts() -> None:
    for preset_id in ("dislocated_quality", "policy_import_substitution", "supply_chain"):
        preset = PRESETS[preset_id]
        assert preset.gather_guidance.strip()
        assert preset.skeptic_guidance.strip()

    with pytest.raises(ValidationError):
        PipelineEvent(event="ticker", run_id="r1", stage=1, ticker=None)
    with pytest.raises(ValidationError):
        PipelineEvent(event="result", run_id="r1", stage=3, brief=None)
    with pytest.raises(ValidationError):
        PipelineEvent(event="error", run_id="r1", stage=2, message="   ")
    with pytest.raises(ValidationError):
        SearchQueryPlan(queries=[])
    with pytest.raises(ValidationError):
        SynthesisDraft(
            action="BUY",
            thesis="Valid thesis",
            citations=[HttpUrl("https://example.com/1")],
            extra_field="forbidden",  # type: ignore[call-arg]
        )

    brief = DiscoveryBrief(
        run_id="r1",
        preset="supply_chain",
        candidates=[],
        generated_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    ev = PipelineEvent(event="result", run_id="r1", stage=3, brief=brief)
    assert ev.brief == brief


def test_fast_gear_supply_chain_completes_all_three_stages() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def _gen(
        _model: str, prompt: str, system: str | None, schema: type[BaseModel] | None
    ) -> str:
        name = schema.__name__ if schema else "None"
        calls.append((name, prompt, system))
        if schema is SearchQueryPlan:
            if "Stage 2" in prompt or "Skeptic" in (system or ""):
                return json.dumps({"queries": ["TEST.NS customer concentration risk"]})
            return json.dumps({"queries": ["India EV chokepoint listed suppliers"]})
        if schema is Stage1Extraction:
            return json.dumps(
                {"packs": [json.loads(_evidence_pack("TEST.NS").model_dump_json())]}
            )
        if schema is RiskVerdict:
            return json.dumps(
                {
                    "ticker": "TEST.NS",
                    "status": "VERIFIED",
                    "allow_buy": True,
                    "red_flags": [],
                    "disconfirming_evidence": ["Single-plant location risk noted."],
                    "disconfirming_urls": ["https://example.com/risk"],
                    "rationale": "Sole certified supplier with 3-year qualification moat.",
                }
            )
        if schema is SynthesisDraft:
            return json.dumps(
                {
                    "action": "BUY",
                    "thesis": "Chokepoint supplier backed by audited ledger metrics.",
                    "citations": ["https://example.com/filing"],
                }
            )
        raise AssertionError(f"Unexpected schema: {name}")

    def _search(query: str, _max: int) -> list[dict[str, Any]]:
        return [
            {
                "url": "https://example.com/filing",
                "title": "NSE Filing",
                "content": f"Evidence for {query}: commissioned capacity ready.",
            }
        ]

    events: list[PipelineEvent] = []
    client = GuardedGeminiClient(
        _test_settings(), generate_fn=_gen, retry_delays=(0.01, 0.02, 0.03)
    )
    brief = run_pipeline(
        run_id="run-fast-1",
        preset_id="supply_chain",
        settings=_test_settings(),
        context="EV power electronics",
        llm_client=client,
        search_fn=_search,
        ticker_factory=_ticker_factory(
            {"TEST.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20)}
        ),
        on_event=events.append,
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )

    assert len(brief.candidates) == 1
    assert brief.candidates[0].ticker == "TEST.NS"
    assert brief.candidates[0].action == "BUY"
    assert brief.candidates[0].ledger.verify_digest() is True
    assert [e.event for e in events] == ["stage", "ticker", "stage", "stage", "result"]
    assert any("6" in prompt for name, prompt, _ in calls if name == "SearchQueryPlan")


def test_fast_gear_quant_first_screens_first_and_handles_empty_survivors() -> None:
    search_calls = 0

    def _search(_query: str, _max: int) -> list[dict[str, Any]]:
        nonlocal search_calls
        search_calls += 1
        return []

    def _gen(
        _model: str, _prompt: str, _system: str | None, _schema: type[BaseModel] | None
    ) -> str:
        raise AssertionError("LLM must not be called when 0 seed tickers survive kill-switch")

    client = GuardedGeminiClient(
        _test_settings(), generate_fn=_gen, retry_delays=(0.01, 0.02, 0.03)
    )
    # No drawdown -> fails dislocated_quality kill-switch across all seed tickers
    brief = run_pipeline(
        run_id="run-dq-empty",
        preset_id="dislocated_quality",
        settings=_test_settings(),
        llm_client=client,
        search_fn=_search,
        ticker_factory=_ticker_factory(
            {"TCS.NS": _FakeTicker(_healthy_info(price=99.0, high=100.0), [99.0] * 20, [5e5] * 20)}
        ),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    assert brief.candidates == []
    assert search_calls == 0

    # With 1 passing seed ticker (TCS.NS at 20% drawdown), Stage 1 searches only for survivor
    def _gen_survivor(
        _model: str, _prompt: str, _system: str | None, schema: type[BaseModel] | None
    ) -> str:
        if schema is SearchQueryPlan:
            return json.dumps({"queries": ["TCS.NS Q3 margin headwind"], "tickers": ["TCS.NS"]})
        if schema is Stage1Extraction:
            return json.dumps(
                {
                    "packs": [
                        {
                            "ticker": "TCS.NS",
                            "preset": "dislocated_quality",
                            "facts": [
                                {
                                    "fact_type": "filing",
                                    "claim": "Deal TCV stabilized while BFSI softness eased.",
                                    "source_url": "https://example.com/tcs",
                                }
                            ],
                            "snippets": [
                                {
                                    "url": "https://example.com/tcs",
                                    "quote": "Sequential operating margin improved 40 bps.",
                                }
                            ],
                        }
                    ]
                }
            )
        if schema is RiskVerdict:
            return json.dumps(
                {
                    "ticker": "TCS.NS",
                    "status": "VERIFIED",
                    "allow_buy": True,
                    "red_flags": [],
                    "disconfirming_evidence": ["GenAI pricing pressure on legacy ADM."],
                    "disconfirming_urls": ["https://example.com/tcs-bear"],
                    "rationale": "Temporary client furlough, moat and cash conversion intact.",
                }
            )
        if schema is SynthesisDraft:
            return json.dumps(
                {
                    "action": "WATCH",
                    "thesis": "Audited drawdown with stabilizing margins.",
                    "citations": ["https://example.com/tcs"],
                }
            )
        raise AssertionError(f"Unexpected schema: {schema}")

    def _search_tcs(_q: str, _m: int) -> list[dict[str, Any]]:
        return [{"url": "https://example.com/tcs", "title": "TCS", "content": "Margin +40 bps"}]

    client2 = GuardedGeminiClient(
        _test_settings(), generate_fn=_gen_survivor, retry_delays=(0.01, 0.02, 0.03)
    )
    brief2 = run_pipeline(
        run_id="run-dq-ok",
        preset_id="dislocated_quality",
        settings=_test_settings(),
        llm_client=client2,
        search_fn=_search_tcs,
        ticker_factory=_ticker_factory(
            {"TCS.NS": _FakeTicker(_healthy_info(price=80.0, high=100.0), [80.0] * 20, [5e5] * 20)}
        ),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    assert [c.ticker for c in brief2.candidates] == ["TCS.NS"]


def test_standard_gear_stage2_parse_retry_tags_unverified_and_blocks_buy() -> None:
    verdict_attempts = 0

    def _gen(
        _model: str, _prompt: str, _system: str | None, schema: type[BaseModel] | None
    ) -> str:
        nonlocal verdict_attempts
        if schema is SearchQueryPlan:
            return json.dumps({"queries": ["India PLI electronics listed"]})
        if schema is Stage1Extraction:
            pack = json.loads(_evidence_pack("TEST.NS").model_dump_json())
            pack["preset"] = "policy_import_substitution"
            return json.dumps({"packs": [pack]})
        if schema is RiskVerdict:
            verdict_attempts += 1
            return "{malformed json"
        if schema is SynthesisDraft:
            # Even if Stage 3 tries BUY, fail-closed gating must block BUY when UNVERIFIED
            return json.dumps(
                {
                    "action": "BUY",
                    "thesis": "Attempted BUY despite unverified status.",
                    "citations": ["https://example.com/filing"],
                }
            )
        raise AssertionError("Unexpected schema")

    client = GuardedGeminiClient(
        _test_settings(), generate_fn=_gen, retry_delays=(0.01, 0.02, 0.03)
    )
    brief = run_pipeline(
        run_id="run-retry-1",
        preset_id="policy_import_substitution",
        settings=_test_settings(),
        llm_client=client,
        search_fn=lambda _q, _m: [
            {"url": "https://example.com/filing", "title": "PLI", "content": "BIS approved."}
        ],
        ticker_factory=_ticker_factory(
            {"TEST.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20)}
        ),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    assert verdict_attempts == 2  # initial try + exactly 1 retry
    cand = brief.candidates[0]
    assert cand.verdict.status == "UNVERIFIED"
    assert cand.verdict.allow_buy is False
    assert cand.action == "UNVERIFIED"


def test_standard_gear_stage2_crash_aborts_run_with_error_event() -> None:
    def _gen(
        _model: str, _prompt: str, _system: str | None, schema: type[BaseModel] | None
    ) -> str:
        if schema is SearchQueryPlan:
            return json.dumps({"queries": ["India supply chain chokepoint"]})
        if schema is Stage1Extraction:
            return json.dumps({"packs": [json.loads(_evidence_pack("TEST.NS").model_dump_json())]})
        if schema is RiskVerdict:
            raise RuntimeError("Stage 2 model crashed")
        raise AssertionError("Stage 3 must not execute after Stage 2 crash")

    events: list[PipelineEvent] = []
    client = GuardedGeminiClient(
        _test_settings(),
        generate_fn=_gen,
        sleep_fn=lambda _s: None,
        retry_delays=(0.01, 0.02, 0.03),
    )
    with pytest.raises(PipelineError):
        run_pipeline(
            run_id="run-crash-1",
            preset_id="supply_chain",
            settings=_test_settings(),
            llm_client=client,
            search_fn=lambda _q, _m: [
                {"url": "https://example.com/filing", "title": "Doc", "content": "Chokepoint."}
            ],
            ticker_factory=_ticker_factory(
                {"TEST.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20)}
            ),
            on_event=events.append,
        )
    assert events[-1].event == "error"
    assert events[-1].stage == 2


def test_vault_gear_stage2_isolation_and_stage3_ledger_truth_and_tamper_abort() -> None:
    stage2_prompts: list[tuple[str, str | None]] = []
    stage1_sentinel = "STAGE1_PROSE_SECRET_HYPOTHESIS_DO_NOT_LEAK"

    def _gen(
        _model: str, prompt: str, system: str | None, schema: type[BaseModel] | None
    ) -> str:
        if schema is SearchQueryPlan:
            if "Stage 2" in prompt or "Skeptic" in (system or ""):
                stage2_prompts.append((prompt, system))
                return json.dumps({"queries": ["TEST.NS red flags"]})
            return json.dumps({"queries": [f"supply chain {stage1_sentinel}"]})
        if schema is Stage1Extraction:
            return json.dumps(
                {
                    "packs": [
                        json.loads(
                            _evidence_pack(
                                "TEST.NS",
                                snippet_quote=(
                                    "Web blog claims ROIC is 99.0% and trailing PE is 5.0."
                                ),
                            ).model_dump_json()
                        )
                    ]
                }
            )
        if schema is RiskVerdict:
            stage2_prompts.append((prompt, system))
            return json.dumps(
                {
                    "ticker": "TEST.NS",
                    "status": "CAUTION",
                    "allow_buy": False,
                    "red_flags": ["Conflicting unverified web numbers"],
                    "disconfirming_evidence": ["Web ROIC claim contradicts filing"],
                    "disconfirming_urls": ["https://example.com/filing"],
                    "rationale": "Hold for verification.",
                }
            )
        if schema is SynthesisDraft:
            return json.dumps(
                {
                    "action": "WATCH",
                    "thesis": "Using strictly audited yfinance ledger metrics.",
                    "citations": ["https://example.com/filing"],
                }
            )
        raise AssertionError(f"Unexpected schema: {schema}")

    client = GuardedGeminiClient(
        _test_settings(), generate_fn=_gen, retry_delays=(0.01, 0.02, 0.03)
    )
    brief = run_pipeline(
        run_id="run-vault-1",
        preset_id="supply_chain",
        settings=_test_settings(),
        context=stage1_sentinel,
        llm_client=client,
        search_fn=lambda _q, _m: [
            {
                "url": "https://example.com/filing",
                "title": "Blog",
                "content": "Web blog claims ROIC is 99.0% and trailing PE is 5.0.",
            }
        ],
        ticker_factory=_ticker_factory(
            {"TEST.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20)}
        ),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )

    # ASI07: Stage 2 received zero Stage 1 query/context prose
    assert len(stage2_prompts) >= 1
    for s2_prompt, s2_sys in stage2_prompts:
        assert stage1_sentinel not in s2_prompt
        assert stage1_sentinel not in (s2_sys or "")

    # ASI06: Stage 3 preserved yfinance LedgerRow numbers and ignored conflicting web numbers (99/5)
    row = brief.candidates[0].ledger
    assert row.roic_pct != Decimal("99.0")
    assert row.trailing_pe == Decimal("22")

    # ASI06: Tamper-hash mismatch aborts Stage 3 before LLM call
    tampered_row = _sealed_row("TEST.NS").model_copy(update={"mcap_cr": Decimal("999999")})
    tampered_ledger = CandidateLedger.model_construct(
        preset="supply_chain", rows=[tampered_row], rejected={}
    )
    verdicts = {
        "TEST.NS": RiskVerdict(
            ticker="TEST.NS",
            status="VERIFIED",
            allow_buy=True,
            red_flags=[],
            disconfirming_evidence=["None"],
            disconfirming_urls=[HttpUrl("https://example.com/filing")],
            rationale="Clean.",
        )
    }

    def _fail_if_called(
        _m: str, _p: str, _s: str | None, _sc: type[BaseModel] | None
    ) -> str:
        raise AssertionError("Stage 3 LLM must not run when ledger digest fails")

    tamper_client = GuardedGeminiClient(_test_settings(), generate_fn=_fail_if_called)
    with pytest.raises((LedgerTamperError, PipelineError)):
        run_stage3_synthesize(
            run_id="run-tamper",
            preset_id="supply_chain",
            ledger=tampered_ledger,
            packs={"TEST.NS": _evidence_pack("TEST.NS")},
            verdicts=verdicts,
            llm_client=tamper_client,
            as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
        )


def test_web_first_pipeline_resolves_prefixed_and_bare_indian_tickers_with_packs() -> None:
    """Prefixed or bare NSE tickers resolve to .NS and still pair EvidencePack in Stage 2/3."""
    seen_s2_prompts: list[str] = []

    def _gen(
        _model: str, prompt: str, _sys: str | None, schema: type[BaseModel] | None
    ) -> str:
        if schema is SearchQueryPlan:
            plan = SearchQueryPlan(queries=["India capex PLI"], tickers=["NSE:TEST", "DIXON"])
            return plan.model_dump_json()
        if schema is Stage1Extraction:
            return json.dumps(
                {
                    "packs": [
                        json.loads(_evidence_pack("NSE:TEST").model_dump_json()),
                        json.loads(_evidence_pack("DIXON").model_dump_json()),
                    ]
                }
            )
        if schema is RiskVerdict:
            seen_s2_prompts.append(prompt)
            ticker = "DIXON.NS" if "DIXON.NS" in prompt else "TEST.NS"
            return RiskVerdict(
                ticker=ticker,
                status="VERIFIED",
                allow_buy=True,
                rationale="Verified capex ramp.",
            ).model_dump_json()
        if schema is SynthesisDraft:
            return SynthesisDraft(
                action="BUY",
                thesis="Commissioned capacity drives growth.",
                citations=[HttpUrl("https://example.com/filing")],
            ).model_dump_json()
        raise AssertionError(f"Unexpected schema: {schema}")

    brief = run_pipeline(
        run_id="run-norm-1",
        preset_id="supply_chain",
        settings=_test_settings(),
        llm_client=GuardedGeminiClient(_test_settings(), generate_fn=_gen),
        search_fn=lambda _q, _m: [
            {"url": "https://example.com/filing", "title": "Filing", "content": "Capacity up."}
        ],
        ticker_factory=_ticker_factory(
            {
                "TEST.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20),
                "DIXON.NS": _FakeTicker(_healthy_info(), [100.0] * 20, [200_000.0] * 20),
            }
        ),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    assert [c.ticker for c in brief.candidates] == ["TEST.NS", "DIXON.NS"]
    assert all("EvidencePack: null" not in p for p in seen_s2_prompts)


def test_web_first_pipeline_handles_all_unknown_prefixed_tickers_cleanly() -> None:
    def _gen(
        _model: str, _p: str, _sys: str | None, schema: type[BaseModel] | None
    ) -> str:
        if schema is SearchQueryPlan:
            return SearchQueryPlan(queries=["India PLI"], tickers=["NSE:MISSING"]).model_dump_json()
        if schema is Stage1Extraction:
            pack = json.loads(_evidence_pack("NSE:MISSING").model_dump_json())
            return json.dumps({"packs": [pack]})
        raise AssertionError(f"Unexpected schema: {schema}")

    brief = run_pipeline(
        run_id="run-norm-empty",
        preset_id="policy_import_substitution",
        settings=_test_settings(),
        llm_client=GuardedGeminiClient(_test_settings(), generate_fn=_gen),
        search_fn=lambda _q, _m: [
            {"url": "https://example.com/filing", "title": "News", "content": "PLI news."}
        ],
        ticker_factory=_ticker_factory({}),
        as_of=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )
    assert brief.candidates == []
