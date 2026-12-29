"""Route B analysis scoped to one monitor round. Orders never leave the parent."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from time import perf_counter

from backend.symbol_analysis import SymbolAnalysis, analyze_symbol
from core.ashare_behavioral_factor import E30_MODEL_KEY
from core.decision_mode import ALGORITHM_ONLY, normalize_decision_mode
from jobs.market_monitor_common import CONFIG_PATH, _PROJECT_ROOT, log
from jobs.market_monitor_quotes import (
    BEHAVIORAL_TIMEZONE, _parse_factor_timestamp, _read_behavioral_state,
)

WORKERS = 4
# Only cap speculative work. Every unfinished symbol goes through the original path.
PREPARE_TIMEOUT_S = 90
STATE_PATH = _PROJECT_ROOT / "data" / "behavioral_factor_state.json"


def _can_reuse(symbol, factor):
    if (factor.get("symbol") != symbol or factor.get("model_key") != E30_MODEL_KEY
            or not isinstance(factor.get("low_confidence"), bool)):
        return False
    if not factor.get("low_confidence"):
        return True
    # A failed eligibility gate is a valid assessment. Missing data is not.
    return (factor.get("eligible") is False and
            str(factor.get("reason", "")).split(";")[0] == "eligibility_gate_failed")


def _worker_results(tasks):
    """Bound the whole pool wait, including crashed or wedged Windows children."""
    import multiprocessing as mp

    deadline = perf_counter() + PREPARE_TIMEOUT_S
    results = {}
    try:
        with mp.get_context("spawn").Pool(WORKERS) as pool:
            pending = {s: pool.apply_async(analyze_symbol, (s, frame)) for s, frame in tasks.items()}
            for symbol, job in pending.items():
                try:
                    result = job.get(timeout=max(0, deadline - perf_counter()))
                    if result.symbol == symbol:
                        results[symbol] = result
                except Exception as exc:
                    log.warning("并行准备回退串行 symbol=%s reason=%s", symbol, type(exc).__name__)
    except Exception:
        log.exception("并行池不可用，未完成标的回退串行")
    return results


def _version():
    # data_version tracks other connections. total_changes covers writes on ours.
    from utils.akshare_data import _STORE
    conn = _STORE.conn
    return conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes


def _same_history(histories):
    from utils.akshare_data import get_history_data
    return all(frame.equals(get_history_data(s, "2y")) for s, frame in histories.items())


@dataclass
class RoundAnalysis:
    factors: dict
    histories: dict
    state: dict
    config: bytes
    ready: dict[str, SymbolAnalysis] = field(default_factory=dict)
    data_version: tuple | None = None
    used: int = 0
    repairs_saved: int = 0

    def _unchanged(self):
        if self.config != CONFIG_PATH.read_bytes() or self.state != _read_behavioral_state(STATE_PATH):
            return False
        pending = self.state.get("pending_target_update") or {}
        due = _parse_factor_timestamp(pending.get("targets_effective_at"))
        if due and due <= datetime.now(BEHAVIORAL_TIMEZONE):
            return False
        version = _version()
        if version != self.data_version:
            if not _same_history(self.histories) or _version() != version:
                return False
            self.data_version = version
        return True

    def take(self, req):
        """Consume once, in the original decision order. Never cache a decision."""
        result = self.ready.pop(req.symbol, None)
        if result is None:
            return None
        try:
            if not self._unchanged():
                self.ready.clear()
                log.warning("同轮数据或配置变化，剩余标的回退串行")
                return None
            from backend.server import _behavioral_universe_rows
            from utils.akshare_data import get_history_data
            factor = self.factors[req.symbol]
            if (req.market != "a" or req.behavioral_factor != factor or
                    normalize_decision_mode(req.decision_mode, market=req.market) != ALGORITHM_ONLY):
                return None
            if not self.histories[req.symbol].equals(get_history_data(req.symbol, "2y")):
                self.ready.clear()
                log.warning("日线变化，剩余标的回退串行 symbol=%s", req.symbol)
                return None
            if factor.get("low_confidence"):
                universe = _behavioral_universe_rows(req.symbol, name=req.name, holdings=req.holdings)
                if {row["symbol"] for row in universe} != self.factors.keys():
                    return None
                self.repairs_saved += 1
            self.used += 1
            return result
        except Exception as exc:
            log.warning("同轮校验失败，回退串行 symbol=%s reason=%s", req.symbol, type(exc).__name__)
            return None


def prepare_round(stocks, factors, histories, primary_model):
    """Build a private, fully validated E30 batch, or use ordinary committee calls."""
    from core.transaction_cost_portfolio import ROUTE_B_MODEL_KEY
    from services.ashare_allocation import active_model_key
    if (primary_model != ROUTE_B_MODEL_KEY or not histories or
            normalize_decision_mode(market="a") != ALGORITHM_ONLY):
        return None
    try:
        symbols = [row["symbol"] for row in stocks if row.get("market", "a") == "a"]
        if (len(set(symbols)) != len(symbols) or set(symbols) != histories.keys()
                or set(symbols) != factors.keys() or active_model_key() != primary_model):
            log.warning("股票池、行情覆盖或模型不一致，回退串行")
            return None
        state = _read_behavioral_state(STATE_PATH)
        revision = state.get("targets_effective_at") or state.get("rebalance_date")
        if (not revision or state.get("model") != E30_MODEL_KEY or
                any(f.get("target_revision") != revision for f in factors.values()) or
                any(getattr(frame, "empty", True) for frame in histories.values())):
            log.warning("因子版本或日线无效，回退串行")
            return None
        batch = RoundAnalysis(deepcopy(factors), histories, state, CONFIG_PATH.read_bytes())
        tasks = {s: histories[s] for s in symbols if _can_reuse(s, factors[s])}
        if not tasks:
            return None
        batch.ready = _worker_results(tasks)
        if not batch.ready or not batch._unchanged():
            log.warning("并行结果不可用或数据已变化，回退串行")
            return None
        log.info("单股并行准备 workers=%d ready=%d fallback=%d slowest=%s",
                 WORKERS, len(batch.ready), len(symbols) - len(batch.ready),
                 ",".join(f"{a.symbol}/{a.elapsed:.3f}s" for a in
                          sorted(batch.ready.values(), key=lambda a: -a.elapsed)[:5]))
        return batch
    except Exception:
        log.exception("并行准备异常，使用原串行路径")
        return None
