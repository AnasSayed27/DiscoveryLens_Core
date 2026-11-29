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
            seed_tickers=(
                "TCS.NS",
                "INFY.NS",
                "PIDILITIND.NS",
                "ASIANPAINT.NS",
                "TITAN.NS",
                "NESTLEIND.NS",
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
        ),
    }
)


def get_preset(name: str) -> StrategyPreset:
    """Return a validated StrategyPreset by ID or raise KeyError."""
    if name not in PRESETS:
        raise KeyError(f"Unknown strategy preset: {name}")
    return PRESETS[cast(PresetId, name)]
