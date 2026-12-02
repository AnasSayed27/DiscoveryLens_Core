"""3-stage isolated research pipeline (Gather -> Skeptic -> Synthesize)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from core import schemas as sc
from core.config import Settings, sanitize_error
from core.ledger import (
    LedgerDataError,
    normalize_ticker,
    screen_candidates,
    verify_ledger_integrity,
)
from core.llm import GuardedGeminiClient
from core.presets import get_preset
from core.tools import GuardedTavilyClient, SearchFn

_STAGE1_SYS = (
    "Stage 1 Gatherer: return ONLY typed facts and raw quoted URL snippets. "
    "Use Yahoo Finance symbols (.NS for NSE, .BO for BSE; never NSE:/BSE: prefixes). "
    "Zero recommendations or summary prose. Spread queries across distinct angles."
)
_STAGE2_SYS = (
    "Stage 2 Skeptic (Devil's Advocate): hunt exclusively for disconfirming evidence, "
    "failure modes, and bear-case risks. Return strict RiskVerdict JSON."
)
_STAGE3_SYS = (
    "Stage 3 Synthesizer: treat LedgerRow numbers as sole financial truth; ignore any "
    "conflicting web numbers. Never recommend BUY unless RiskVerdict allows it."
)
EventCb = Callable[[sc.PipelineEvent], None] | None


class PipelineError(RuntimeError):
    """Sanitized pipeline failure raised when an isolated stage or integrity check aborts."""


def _emit(on_event: EventCb, event: sc.PipelineEvent) -> None:
    if on_event is not None:
        on_event(event)


def _emit_stage(on_event: EventCb, run_id: str, stage: Literal[1, 2, 3], msg: str) -> None:
    _emit(on_event, sc.PipelineEvent(event="stage", run_id=run_id, stage=stage, message=msg))


def _snippets(results: list[sc.SearchToolResult]) -> str:
    blocks = [item.wrapped_snippet for res in results for item in res.results]
    return "\n\n".join(blocks) if blocks else "NO_WEB_RESULTS"


def _ask[T: BaseModel](
    llm: GuardedGeminiClient, prompt: str, system: str, schema: type[T]
) -> T:
    resp = llm.generate_text(prompt, system_instruction=system, response_schema=schema)
    return schema.model_validate_json(resp.text)


def _run_search_plan(
    llm: GuardedGeminiClient, tavily: GuardedTavilyClient, prompt: str, system: str
) -> tuple[sc.SearchQueryPlan, list[sc.SearchToolResult]]:
    plan = _ask(llm, prompt, system, sc.SearchQueryPlan)
    results: list[sc.SearchToolResult] = []
    for query in plan.queries:
        res = tavily.search(query)
        if res.status == "BUDGET_EXCEEDED":
            break
        if res.status == "OK":
            results.append(res)
    return plan, results


def _norm_key(raw: str) -> str:
    try:
        return normalize_ticker(raw)
    except LedgerDataError:
        return raw.strip().upper()


def _extract_packs(
    llm: GuardedGeminiClient, preset_id: sc.PresetId, scope: str, web: list[sc.SearchToolResult]
) -> dict[str, sc.EvidencePack]:
    prompt = f"Extract Stage1Extraction ({scope}, {preset_id}) strictly from:\n{_snippets(web)}"
    ext = _ask(llm, prompt, _STAGE1_SYS, sc.Stage1Extraction)
    return {_norm_key(p.ticker): p for p in ext.packs}


def _emit_tickers(on_event: EventCb, run_id: str, ledger: sc.CandidateLedger) -> None:
    for row in ledger.rows:
        _emit(on_event, sc.PipelineEvent(event="ticker", run_id=run_id, stage=1, ticker=row.ticker))


def _stage1_gather(
    run_id: str, preset: sc.StrategyPreset, settings: Settings, context: str,
    llm: GuardedGeminiClient, search_fn: SearchFn | None,
    ticker_factory: Callable[[str], Any] | None, on_event: EventCb, stamp: datetime,
) -> tuple[sc.CandidateLedger, dict[str, sc.EvidencePack]]:
    _emit_stage(on_event, run_id, 1, "Stage 1: Gather")
    tavily = GuardedTavilyClient.for_stage(settings, stage=1, search_fn=search_fn)
    ctx = context.strip() or "None"
    if preset.quant_first:
        ledger = screen_candidates(
            preset.seed_tickers, preset=preset.id, ticker_factory=ticker_factory, as_of=stamp
        )
        _emit_tickers(on_event, run_id, ledger)
        if not ledger.rows:
            return ledger, {}
        tickers_str = ", ".join(r.ticker for r in ledger.rows)
        q_prompt = (
            f"Stage 1 Gather ({preset.label}) | Budget: {tavily.remaining_budget} searches max.\n"
            f"Focus: {preset.gather_guidance}\nTickers: {tickers_str}\nContext: {ctx}"
        )
        _, web = _run_search_plan(llm, tavily, q_prompt, _STAGE1_SYS)
        return ledger, _extract_packs(llm, preset.id, f"[{tickers_str}]", web)

    q_prompt = (
        f"Stage 1 Gather ({preset.label}) | Budget: {tavily.remaining_budget} searches max.\n"
        f"Theme: {preset.search_focus}\nGuidance: {preset.gather_guidance}\nContext: {ctx}"
    )
    plan, web = _run_search_plan(llm, tavily, q_prompt, _STAGE1_SYS)
    packs = _extract_packs(llm, preset.id, "NSE/BSE/US candidates", web)
    cands = list(dict.fromkeys([*packs.keys(), *(t.strip().upper() for t in plan.tickers if t)]))
    ledger = screen_candidates(cands, preset=preset.id, ticker_factory=ticker_factory, as_of=stamp)
    for row in ledger.rows:
        if row.ticker not in packs and "." in row.ticker:
            bare = row.ticker.rsplit(".", 1)[0]
            if bare in packs:
                packs[row.ticker] = packs[bare]
    _emit_tickers(on_event, run_id, ledger)
    return ledger, packs


def _stage2_skeptic(
    run_id: str, preset: sc.StrategyPreset, settings: Settings, ledger: sc.CandidateLedger,
    packs: Mapping[str, sc.EvidencePack], llm: GuardedGeminiClient,
    search_fn: SearchFn | None, on_event: EventCb,
) -> dict[str, sc.RiskVerdict]:
    _emit_stage(on_event, run_id, 2, "Stage 2: Skeptic")
    if not ledger.rows:
        return {}
    tavily = GuardedTavilyClient.for_stage(settings, stage=2, search_fn=search_fn)
    verdicts: dict[str, sc.RiskVerdict] = {}
    for row in ledger.rows:
        pack = packs.get(row.ticker)
        pack_json = pack.model_dump_json() if pack is not None else "null"
        web_snippets = "NO_WEB_RESULTS"
        if tavily.remaining_budget > 0:
            q_prompt = (
                f"Stage 2 Skeptic | Budget: {tavily.remaining_budget} searches remaining.\n"
                f"Ticker: {row.ticker}\nSkeptic rules: {preset.skeptic_guidance}\n"
                f"EvidencePack: {pack_json}"
            )
            _, web = _run_search_plan(llm, tavily, q_prompt, _STAGE2_SYS)
            web_snippets = _snippets(web)
        v_prompt = (
            f"Audit {row.ticker} for disconfirming evidence.\nSkeptic: {preset.skeptic_guidance}\n"
            f"Audited LedgerRow: {row.model_dump_json()}\nEvidencePack: {pack_json}\n"
            f"Disconfirming Web Snippets:\n{web_snippets}"
        )
        verdict: sc.RiskVerdict | None = None
        for _ in range(2):
            try:
                verdict = _ask(llm, v_prompt, _STAGE2_SYS, sc.RiskVerdict)
                break
            except (ValidationError, json.JSONDecodeError):
                continue
        verdicts[row.ticker] = verdict or sc.RiskVerdict(
            ticker=row.ticker, status="UNVERIFIED", allow_buy=False,
            red_flags=["Stage 2 RiskVerdict schema validation failed after retry"],
            rationale="Fail-closed: Stage 2 output failed validation; BUY blocked.",
        )
    return verdicts


def run_stage3_synthesize(
    *, run_id: str, preset_id: sc.PresetId, ledger: sc.CandidateLedger,
    packs: Mapping[str, sc.EvidencePack], verdicts: Mapping[str, sc.RiskVerdict],
    llm_client: GuardedGeminiClient, on_event: EventCb = None, as_of: datetime | None = None,
) -> sc.DiscoveryBrief:
    """Verify ledger SHA-256 integrity and synthesize final DiscoveryBrief."""
    _emit_stage(on_event, run_id, 3, "Stage 3: Synthesize")
    verify_ledger_integrity(ledger)
    stamp = as_of or datetime.now(UTC)
    candidates: list[sc.BriefCandidate] = []
    for row in ledger.rows:
        verdict, pack = verdicts[row.ticker], packs.get(row.ticker)
        s_prompt = (
            f"Synthesize brief for {row.ticker}.\n"
            f"AUTHORITATIVE LedgerRow (only valid financial numbers): {row.model_dump_json()}\n"
            f"EvidencePack: {pack.model_dump_json() if pack else 'null'}\n"
            f"RiskVerdict: {verdict.model_dump_json()}"
        )
        draft = _ask(llm_client, s_prompt, _STAGE3_SYS, sc.SynthesisDraft)
        action = draft.action
        if verdict.status == "UNVERIFIED":
            action = "UNVERIFIED"
        elif action == "BUY" and (not verdict.allow_buy or verdict.status == "REJECT"):
            action = "PASS" if verdict.status == "REJECT" else "WATCH"
        candidates.append(sc.BriefCandidate(
            ticker=row.ticker, action=action, ledger=row, verdict=verdict,
            thesis=draft.thesis, citations=draft.citations,
        ))
    brief = sc.DiscoveryBrief(
        run_id=run_id, preset=preset_id, candidates=candidates, generated_at=stamp
    )
    _emit(on_event, sc.PipelineEvent(event="result", run_id=run_id, stage=3, brief=brief))
    return brief


def run_pipeline(
    *, run_id: str, preset_id: sc.PresetId, settings: Settings, context: str = "",
    llm_client: GuardedGeminiClient | None = None, search_fn: SearchFn | None = None,
    ticker_factory: Callable[[str], Any] | None = None, on_event: EventCb = None,
    as_of: datetime | None = None,
) -> sc.DiscoveryBrief:
    """Execute the isolated 3-stage discovery pipeline end-to-end."""
    preset = get_preset(preset_id)
    llm = llm_client or GuardedGeminiClient(settings)
    stamp = as_of or datetime.now(UTC)
    stage: Literal[1, 2, 3] = 1
    try:
        ledger, packs = _stage1_gather(
            run_id, preset, settings, context, llm, search_fn, ticker_factory, on_event, stamp
        )
        stage = 2
        verdicts = _stage2_skeptic(
            run_id, preset, settings, ledger, packs, llm, search_fn, on_event
        )
        stage = 3
        return run_stage3_synthesize(
            run_id=run_id, preset_id=preset_id, ledger=ledger, packs=packs,
            verdicts=verdicts, llm_client=llm, on_event=on_event, as_of=stamp,
        )
    except Exception as exc:
        msg = sanitize_error(exc, settings)
        _emit(on_event, sc.PipelineEvent(event="error", run_id=run_id, stage=stage, message=msg))
        raise PipelineError(f"Stage {stage} aborted: {msg}") from exc
