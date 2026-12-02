"""Strategy preset table for DiscoveryLens Core (3 locked presets)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import cast

from core.schemas import PresetId, StrategyPreset

PRESETS: Mapping[PresetId, StrategyPreset] = MappingProxyType(
    {
        "dislocated_quality": StrategyPreset(
            id="dislocated_quality",
            label="Dislocated Quality",
            quant_first=True,
            require_dislocation=True,
            search_focus=(
                "High-ROIC non-financial compounders at 52-week drawdown with strong cash flow"
            ),
            seed_tickers=("TCS.NS", "INFY.NS", "PIDILITIND.NS", "ASIANPAINT.NS", "TITAN.NS",
                          "NESTLEIND.NS", "ITC.NS", "HINDUNILVR.NS", "SUNPHARMA.NS", "BRITANNIA.NS",
                          "MARUTI.NS", "DIVISLAB.NS"),
            gather_guidance=(
                "Diagnose the 52-week drawdown cause via filings and concalls; prioritize "
                "concrete operational inflection (margin, volume, or inventory normalization) "
                "and governance/pledge facts over management guidance."
            ),
            skeptic_guidance=(
                "Shock triage: separate temporary external headwinds (destocking, transient "
                "input lag, remediable alerts) from structural moat decay (client loss, "
                "dumping, obsolescence). Reject capital_cycle, demerger, or forensic plays."
            ),
        ),
        "policy_import_substitution": StrategyPreset(
            id="policy_import_substitution",
            label="Policy & Import Substitution",
            quant_first=False,
            require_dislocation=False,
            search_focus=(
                "PLI incentives, tariff protection, domestic capex, and import substitution"
            ),
            seed_tickers=(),
            gather_guidance=(
                "Map policy/tariff/import-bill TAM; verify escrow vs delayed PLI/PSU "
                "receivables, cost parity without subsidies, BIS/customer qualifications, "
                "and commissioned capacity ahead of revenue inflection."
            ),
            skeptic_guidance=(
                "Check failure modes: high publicity/low budget, PLI disbursement delays, "
                "foreign/unlisted capture, policy reversal, domestic overcrowding, "
                "tariff-removal vulnerability, and unbilled PSU receivable bloat."
            ),
        ),
        "supply_chain": StrategyPreset(
            id="supply_chain",
            label="Supply Chain Shift",
            quant_first=False,
            require_dislocation=False,
            search_focus=(
                "China+1 manufacturing wins, export orderbook expansion, and supply chain shifts"
            ),
            seed_tickers=(),
            gather_guidance=(
                "Map booming value chains backward to non-substitutable chokepoints where an "
                "NSE/BSE supplier gets paid earliest; prefer capacity-ready suppliers before "
                "demand inflects over already-priced winners."
            ),
            skeptic_guidance=(
                "Check failure modes: multiple substitutes (no pricing power), cyclical "
                "end-market peak, single-customer concentration, rival capacity additions, "
                "and commodity inputs lacking switching costs."
            ),
        ),
    }
)


def get_preset(name: str) -> StrategyPreset:
    """Return a validated StrategyPreset by ID or raise KeyError."""
    if name not in PRESETS:
        raise KeyError(f"Unknown strategy preset: {name}")
    return PRESETS[cast(PresetId, name)]
