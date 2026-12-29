"""Per-symbol analysis. No portfolio, quote, ledger or order state in worker inputs."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from time import perf_counter
from typing import Any

log = logging.getLogger(__name__)


def regime_statistics(symbol: str, regime_brief: str, *, strict=False):
    regime_probability = None
    conditional_return_stats = None
    try:
        from core.regime_probability import (
            build_probability_table_from_ohlc,
            get_conditional_return_stats,
            get_regime_probability,
        )

        regime_label = ""
        for line in regime_brief.splitlines():
            if line.startswith("REGIME:"):
                regime_label = line.split(":", 1)[1].strip()
                break
        if regime_label:
            prob_table = build_probability_table_from_ohlc([symbol])
            regime_probability = get_regime_probability(
                symbol.upper(), regime_label, table=prob_table,
            )
            conditional_return_stats = get_conditional_return_stats(
                symbol.upper(), regime_label,
            )
    except Exception as e:  # noqa: BLE001
        if strict:
            raise
        log.warning(f"regime 概率表不可用，执行优化退化为指标模型: {type(e).__name__}: {e}")
    return regime_probability, conditional_return_stats


@dataclass(frozen=True)
class SymbolAnalysis:
    symbol: str
    tech_report: str
    metrics: dict
    regime_brief: str
    buy_signals: Any
    regime_stats: tuple
    elapsed: float


def analyze_symbol(symbol: str, history) -> SymbolAnalysis:
    """Use the same functions as the serial path on the round's captured daily bars."""
    start = perf_counter()
    from core.buy_signal_miner import mine_historical_buy_signals
    from core.regime import format_regime_brief
    from utils.akshare_data import analyze_multi_timeframe
    from utils.market_metrics import compute_metrics

    tech = analyze_multi_timeframe(history, symbol)
    metrics = compute_metrics(history)
    brief = format_regime_brief(metrics, symbol=symbol)
    signals = mine_historical_buy_signals(symbol, history)
    stats = regime_statistics(symbol, brief, strict=True)
    return SymbolAnalysis(symbol, tech, metrics, brief, signals, stats, perf_counter() - start)
