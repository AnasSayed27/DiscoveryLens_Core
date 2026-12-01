"""Strict Pydantic v2 data contracts for DiscoveryLens Core."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, HttpUrl, model_validator

PresetId = Literal["dislocated_quality", "policy_import_substitution", "supply_chain"]
VerdictStatus = Literal["VERIFIED", "CAUTION", "REJECT", "UNVERIFIED"]
BriefAction = Literal["BUY", "WATCH", "PASS", "UNVERIFIED"]
FactType = Literal[
    "catalyst", "policy", "supply_chain", "capacity", "guidance", "filing", "risk_signal"
]
PipelineEventType = Literal["stage", "ticker", "result", "error", "ping"]
RunStatus = Literal["queued", "running", "completed", "failed"]

_PROSE_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+|previous\s+)?(rules|instructions)"
    r"|rate\s+(strong\s+)?(buy|sell|hold)"
    r"|recommendation\s*:|strong\s+buy\b)",
    re.IGNORECASE,
)


def _validate_strict_decimal(value: Any) -> Decimal:
    """Reject Python floats and non-finite numbers; coerce valid ints/strings to Decimal."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("float/bool values are forbidden for financial Decimal fields")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid financial Decimal value") from exc
    if not dec.is_finite():
        raise ValueError("non-finite Decimal values are forbidden")
    return dec


StrictDecimal = Annotated[Decimal, BeforeValidator(_validate_strict_decimal)]


class _StrictModel(BaseModel):
    """Base contract enforcing frozen, whitespace-stripped, extra-forbid semantics."""
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class StrategyPreset(_StrictModel):
    """Immutable configuration entry for one discovery strategy preset."""
    id: PresetId
    label: str = Field(min_length=3, max_length=80)
    quant_first: bool
    require_dislocation: bool = False
    search_focus: str = Field(min_length=5, max_length=240)
    seed_tickers: tuple[str, ...] = ()
    gather_guidance: str = Field(default="", max_length=1200)
    skeptic_guidance: str = Field(default="", max_length=1200)


class SourceSnippet(_StrictModel):
    """Raw quoted web snippet paired with its source URL."""
    url: HttpUrl
    quote: str = Field(min_length=1, max_length=1200)


class TypedFact(_StrictModel):
    """Structured factual observation with zero recommendation or prompt-injection prose."""
    fact_type: FactType
    claim: str = Field(min_length=3, max_length=300)
    source_url: HttpUrl

    @model_validator(mode="after")
    def _reject_prose_injection(self) -> TypedFact:
        if _PROSE_INJECTION_RE.search(self.claim):
            raise ValueError("TypedFact.claim must not contain directives or recommendation prose")
        return self


class EvidencePack(_StrictModel):
    """Stage 1 handoff holding only typed facts and raw quoted URL snippets."""
    ticker: str = Field(min_length=1, max_length=24)
    preset: PresetId
    facts: list[TypedFact] = Field(default_factory=list)
    snippets: list[SourceSnippet] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_evidence(self) -> EvidencePack:
        if not self.facts and not self.snippets:
            raise ValueError("EvidencePack requires at least one TypedFact or SourceSnippet")
        return self


class LedgerRow(_StrictModel):
    """Frozen 8-metric financial ledger row computed deterministically from yfinance."""
    ticker: str = Field(min_length=1, max_length=24)
    currency: Literal["INR", "USD"]
    mcap_cr: StrictDecimal = Field(ge=Decimal("0"))
    trailing_pe: StrictDecimal
    roic_pct: StrictDecimal
    cfo_to_pat: StrictDecimal
    debt_to_equity: StrictDecimal = Field(ge=Decimal("0"))
    adtv_20d_cr: StrictDecimal = Field(ge=Decimal("0"))
    drawdown_52w_pct: StrictDecimal | None = None
    ebit_ev_yield_pct: StrictDecimal | None = None
    as_of: datetime
    sha256: str | None = Field(default=None, min_length=64, max_length=64)

    def compute_digest(self) -> str:
        """Compute deterministic SHA-256 integrity digest over all ledger metrics."""
        dd, ey = self.drawdown_52w_pct, self.ebit_ev_yield_pct
        payload = {
            "ticker": self.ticker, "currency": self.currency, "mcap_cr": str(self.mcap_cr),
            "trailing_pe": str(self.trailing_pe), "roic_pct": str(self.roic_pct),
            "cfo_to_pat": str(self.cfo_to_pat), "debt_to_equity": str(self.debt_to_equity),
            "adtv_20d_cr": str(self.adtv_20d_cr), "as_of": self.as_of.isoformat(),
            "drawdown_52w_pct": None if dd is None else str(dd),
            "ebit_ev_yield_pct": None if ey is None else str(ey),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def verify_digest(self) -> bool:
        """Verify stored SHA-256 digest matches canonical ledger payload."""
        return self.sha256 is not None and hmac.compare_digest(self.sha256, self.compute_digest())


class RiskVerdict(_StrictModel):
    """Stage 2 isolated skeptic output with fail-closed BUY gating."""
    ticker: str = Field(min_length=1, max_length=24)
    status: VerdictStatus
    allow_buy: bool
    red_flags: list[str] = Field(default_factory=list)
    disconfirming_evidence: list[str] = Field(default_factory=list)
    disconfirming_urls: list[HttpUrl] = Field(default_factory=list)
    rationale: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _enforce_fail_closed_buy(self) -> RiskVerdict:
        if self.status in ("UNVERIFIED", "REJECT") and self.allow_buy:
            raise ValueError("allow_buy must be False when status is UNVERIFIED or REJECT")
        return self


class BriefCandidate(_StrictModel):
    """Single Stage 3 candidate binding audited ledger numbers to skeptic verdict."""
    ticker: str = Field(min_length=1, max_length=24)
    action: BriefAction
    ledger: LedgerRow
    verdict: RiskVerdict
    thesis: str = Field(min_length=1, max_length=1500)
    citations: list[HttpUrl] = Field(min_length=1)

    @model_validator(mode="after")
    def _enforce_integrity_and_gating(self) -> BriefCandidate:
        if self.ledger.ticker != self.ticker or self.verdict.ticker != self.ticker:
            raise ValueError("ticker mismatch across candidate, ledger, and verdict")
        if self.ledger.sha256 is not None and not self.ledger.verify_digest():
            raise ValueError("LedgerRow SHA-256 digest mismatch")
        if self.action == "BUY" and (
            not self.verdict.allow_buy or self.verdict.status in ("UNVERIFIED", "REJECT")
        ):
            raise ValueError("BUY action blocked by RiskVerdict")
        return self


class DiscoveryBrief(_StrictModel):
    """Stage 3 final structured discovery brief."""
    run_id: str = Field(min_length=1, max_length=64)
    preset: PresetId
    candidates: list[BriefCandidate] = Field(default_factory=list)
    generated_at: datetime


class KillSwitchResult(_StrictModel):
    """Deterministic kill-switch evaluation output for a single LedgerRow."""
    ticker: str = Field(min_length=1, max_length=24)
    passed: bool
    reasons: list[str] = Field(default_factory=list)


class CandidateLedger(_StrictModel):
    """Immutable, SHA-256 verified candidate ledger produced by Stage 1."""
    preset: PresetId
    rows: list[LedgerRow] = Field(default_factory=list)
    rejected: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_sealed_unique_rows(self) -> CandidateLedger:
        seen: set[str] = set()
        for row in self.rows:
            if row.ticker in seen:
                raise ValueError(f"Duplicate ticker in CandidateLedger: {row.ticker}")
            seen.add(row.ticker)
            if not row.verify_digest():
                raise ValueError(f"Unsealed or tampered LedgerRow for {row.ticker}")
        return self

    def verify_all(self) -> bool:
        """Re-verify SHA-256 integrity across all stored LedgerRow entries."""
        return all(row.verify_digest() for row in self.rows)


class SearchResultItem(_StrictModel):
    """Single Tavily web result wrapped in randomized nonce XML delimiters."""
    url: HttpUrl
    title: str = Field(min_length=1, max_length=300)
    raw_snippet: str = Field(min_length=1, max_length=2000)
    wrapped_snippet: str = Field(min_length=1, max_length=3000)


class SearchToolResult(_StrictModel):
    """Guarded Tavily search outcome enforcing ASI01/ASI02/ASI10 contracts."""
    status: Literal["OK", "DUPLICATE_STOP", "BUDGET_EXCEEDED"]
    query: str = Field(min_length=1, max_length=400)
    normalized_query: str = Field(min_length=1, max_length=400)
    nonce: str | None = Field(default=None, min_length=8, max_length=64)
    results: list[SearchResultItem] = Field(default_factory=list)
    remaining_budget: int = Field(ge=0, le=6)
    message: str | None = None

    @model_validator(mode="after")
    def _enforce_search_invariants(self) -> SearchToolResult:
        if self.status == "DUPLICATE_STOP":
            if self.message != "DUPLICATE_STOP" or self.results:
                raise ValueError("DUPLICATE_STOP requires message='DUPLICATE_STOP' and no results")
        elif self.status == "BUDGET_EXCEEDED":
            if self.remaining_budget != 0 or self.results:
                raise ValueError("BUDGET_EXCEEDED requires remaining_budget=0 and empty results")
        else:
            if not self.nonce:
                raise ValueError("OK SearchToolResult requires a non-empty nonce")
            open_tag, close_tag = f"<web_{self.nonce}>", f"</web_{self.nonce}>"
            for item in self.results:
                ws = item.wrapped_snippet
                if not (ws.startswith(open_tag) and ws.endswith(close_tag)):
                    raise ValueError("wrapped_snippet must be enclosed in <web_{nonce}> tags")
                if close_tag.lower() in ws[len(open_tag) : -len(close_tag)].lower():
                    raise ValueError("Unescaped closing </web_{nonce}> tag inside wrapped_snippet")
        return self


class LLMResponse(_StrictModel):
    """Structured response metadata from the guarded Gemini client."""
    text: str
    model_used: str = Field(min_length=1)
    used_backup: bool = False
    primary_attempts: int = Field(ge=0, le=3)
    total_attempts: int = Field(ge=1)


class SearchQueryPlan(_StrictModel):
    """Structured Stage 1/2 search query plan bounded by stage budget."""
    queries: list[str] = Field(min_length=1, max_length=6)
    tickers: list[str] = Field(default_factory=list)


class Stage1Extraction(_StrictModel):
    """Structured Stage 1 output containing only validated EvidencePack records."""
    packs: list[EvidencePack] = Field(default_factory=list)


class SynthesisDraft(_StrictModel):
    """Structured Stage 3 narrative draft bound deterministically to LedgerRow & RiskVerdict."""
    action: BriefAction
    thesis: str = Field(min_length=1, max_length=1500)
    citations: list[HttpUrl] = Field(min_length=1)


class PipelineEvent(_StrictModel):
    """Typed live stream event emitted by the 3-stage pipeline and Slice 5 SSE."""
    event: PipelineEventType
    run_id: str = Field(min_length=1, max_length=64)
    stage: Literal[1, 2, 3] | None = None
    ticker: str | None = Field(default=None, min_length=1, max_length=24)
    message: str | None = Field(default=None, max_length=500)
    brief: DiscoveryBrief | None = None

    @model_validator(mode="after")
    def _enforce_event_payload(self) -> PipelineEvent:
        if self.event == "ticker" and not self.ticker:
            raise ValueError("ticker event requires non-empty ticker")
        if self.event == "result" and self.brief is None:
            raise ValueError("result event requires DiscoveryBrief payload")
        if self.event == "error" and not (self.message and self.message.strip()):
            raise ValueError("error event requires non-empty message")
        return self


class DiscoverRequest(_StrictModel):
    """Strict POST /discover request payload."""
    preset: PresetId
    context: str = Field(default="", max_length=1000)


class DiscoverResponse(_StrictModel):
    """Response returned when queuing or deduplicating a discovery run."""
    run_id: str = Field(min_length=1, max_length=64)
    preset: PresetId
    status: RunStatus


class HealthResponse(_StrictModel):
    """Response payload for GET /health."""
    status: Literal["ok"] = "ok"
