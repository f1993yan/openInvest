"""Standalone local Android engine for OpenInvest (Chaquopy).

Runs 100% locally on the phone with zero server connections:
- Live quotes via Tencent/Sina direct HTTP (utils.market_data_provider)
- Historical OHLCV via Eastmoney/Tencent direct HTTP + SQLite cache (utils.akshare_data)
- Fundamentals via Eastmoney direct HTTP fallback + local JSON cache
- Full desktop-synced quantitative algorithms:
  * A-share behavioral factor (cross-sectional)
  * HK spatio-temporal momentum factor (cross-sectional)
  * A-share transaction-cost regularized portfolio optimizer (with pure-NumPy fallback)
  * Entry/exit points, right-side trend gate, buy signal miner, decision synthesis
  * Repeated-trade & limit-up guards, optimal actionable alert selection
  * Daily A-share stock selection (domestic news + Eastmoney sector fund flows + OHLCV + fundamentals)
- Local SQLite AccountLedger + market_monitor_config.json persistence
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import types
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

log = logging.getLogger("openinvest.phone_engine")

_DATA_DIR: Optional[Path] = None
_INITIALIZED = False
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _ensure_project_root_on_path() -> None:
    here = Path(__file__).resolve()
    # Inside Chaquopy: .../python/phone_engine.py -> parent is python root.
    # During local desktop simulation: .../app/openinvest-core/src/main/python_android/phone_engine.py
    candidates = [here.parent]
    if (here.parents[4] / "core").exists():
        candidates.append(here.parents[4])
    for candidate in candidates:
        s = str(candidate)
        if s not in sys.path:
            sys.path.insert(0, s)


def _install_exchange_calendars_shim() -> None:
    """Provide a pure-Python weekday calendar when exchange_calendars is absent on Android."""
    try:
        import exchange_calendars  # noqa: F401
        return
    except ImportError:
        pass

    class _WeekdayCalendar:
        def __init__(self, code: str) -> None:
            self.name = code

        @staticmethod
        def _to_ts(value: Any) -> pd.Timestamp:
            ts = pd.Timestamp(value)
            if ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            return ts.normalize()

        def is_session(self, day: Any) -> bool:
            return self._to_ts(day).weekday() < 5

        def previous_session(self, session: Any) -> pd.Timestamp:
            ts = self._to_ts(session) - pd.Timedelta(days=1)
            while ts.weekday() >= 5:
                ts -= pd.Timedelta(days=1)
            return ts

        def next_session(self, session: Any) -> pd.Timestamp:
            ts = self._to_ts(session) + pd.Timedelta(days=1)
            while ts.weekday() >= 5:
                ts += pd.Timedelta(days=1)
            return ts

        def date_to_session(self, day: Any, direction: str = "previous") -> pd.Timestamp:
            ts = self._to_ts(day)
            if ts.weekday() < 5:
                return ts
            step = -1 if direction == "previous" else 1
            while ts.weekday() >= 5:
                ts += pd.Timedelta(days=step)
            return ts

    mod = types.ModuleType("exchange_calendars")
    mod.get_calendar = lambda code: _WeekdayCalendar(str(code))  # type: ignore[attr-defined]
    sys.modules["exchange_calendars"] = mod


def _install_portfolio_solver_fallback() -> None:
    """Provide a pure-NumPy projected proximal-gradient solver if cvxpy is unavailable on Android."""
    try:
        import cvxpy  # noqa: F401
        return
    except ImportError:
        pass

    import core.transaction_cost_portfolio as tcp

    def _project_box_sum(v: np.ndarray, lo: np.ndarray, hi: np.ndarray, cap: float) -> np.ndarray:
        x = np.clip(v, lo, hi)
        if x.sum() <= cap + 1e-12:
            return x
        lo_lam = 0.0
        hi_lam = float(np.max(v - lo)) + 1.0
        for _ in range(60):
            mid = 0.5 * (lo_lam + hi_lam)
            s = float(np.clip(v - mid, lo, hi).sum())
            if s > cap:
                lo_lam = mid
            else:
                hi_lam = mid
        return np.clip(v - hi_lam, lo, hi)

    def _constraint_violation(
        w: np.ndarray,
        upper: np.ndarray,
        current: np.ndarray,
        budget_fraction: float,
        floor: float,
        gross_cap: float,
        cost_rate: float,
    ) -> tuple[float, float, float]:
        est_cost = cost_rate * float(np.sum(np.abs(w - current)))
        cash_w = budget_fraction - est_cost - float(w.sum())
        v1 = float(np.max(np.maximum(-w, 0.0))) if len(w) else 0.0
        v2 = float(np.max(np.maximum(w - upper * (1.0 - est_cost), 0.0))) if len(w) else 0.0
        v3 = max(0.0, floor * (1.0 - est_cost) - cash_w)
        v4 = max(0.0, float(w.sum()) - gross_cap * (1.0 - est_cost))
        return est_cost, cash_w, max(v1, v2, v3, v4)

    def _numpy_optimize_portfolio(
        *,
        symbols: list[str],
        current_weights: dict[str, float],
        selected: set[str],
        expected_returns_pct: dict[str, float],
        covariance: np.ndarray,
        budget_fraction: float = 1.0,
        fixed_weight: float = 0.0,
        cash_reserve: float = 0.05,
        parameters: tcp.AllocationParameters = tcp.PARAMETERS,
    ) -> dict[str, Any]:
        n = len(symbols)
        if not n or budget_fraction <= 0:
            return {
                "model": tcp.MODEL_KEY,
                "weights": {s: 0.0 for s in symbols},
                "status": "cash",
                "parameters": tcp.asdict(parameters),
            }

        current = np.array([float(current_weights.get(s, 0.0)) for s in symbols], dtype=float)
        upper = np.array([parameters.max_name_weight if s in selected else 0.0 for s in symbols], dtype=float)
        mu = np.array(
            [
                np.clip(float(expected_returns_pct.get(s, 0.0)), -15.0, 15.0)
                / 100.0
                * parameters.horizon_sessions
                / parameters.alpha_horizon_sessions
                for s in symbols
            ],
            dtype=float,
        )
        cov = np.asarray(covariance, dtype=float)
        cov = 0.5 * (cov + cov.T)

        cost_rate = parameters.fee_rate + parameters.slippage_rate
        exit_cost = cost_rate * float(current.sum())
        attainable_cash = max(0.0, (budget_fraction - exit_cost) / max(1.0 - exit_cost, 1e-12))
        floor = min(max(cash_reserve, 0.0), attainable_cash)
        gross_cap = max(0.0, parameters.max_gross_weight - fixed_weight)
        max_sum = max(0.0, min(budget_fraction - floor, gross_cap))

        eig_max = float(np.max(np.linalg.eigvalsh(cov))) if n > 0 else 0.0
        L = max(1e-4, parameters.risk_aversion * max(0.0, eig_max) + parameters.l2_turnover)
        step = 1.0 / L

        w = _project_box_sum(current.copy(), np.zeros(n), upper, max_sum)
        lo_vec = np.zeros(n)

        for _ in range(400):
            grad = mu - parameters.risk_aversion * (cov @ w) - parameters.l2_turnover * (w - current)
            z = w + step * grad
            diff = z - current
            thresh = step * cost_rate
            w_prox = current + np.sign(diff) * np.maximum(np.abs(diff) - thresh, 0.0)
            for _pass in range(2):
                est_cost = cost_rate * float(np.sum(np.abs(w_prox - current)))
                eff_cap = max(
                    0.0,
                    min(
                        budget_fraction - est_cost - floor * (1.0 - est_cost),
                        gross_cap * (1.0 - est_cost),
                    ),
                )
                eff_hi = upper * max(0.0, 1.0 - est_cost)
                w_prox = _project_box_sum(w_prox, lo_vec, eff_hi, eff_cap)
            if np.max(np.abs(w_prox - w)) < 1e-9:
                w = w_prox
                break
            w = w_prox

        w = np.clip(w, 0.0, upper)
        w[upper == 0] = 0.0
        est_cost, cash_w, violation = _constraint_violation(
            w, upper, current, budget_fraction, floor, gross_cap, cost_rate,
        )
        obj = float(
            mu @ w
            - 0.5 * parameters.risk_aversion * float(w @ cov @ w)
            - est_cost
            - 0.5 * parameters.l2_turnover * float(np.sum((w - current) ** 2))
        )
        return {
            "model": tcp.MODEL_KEY,
            "weights": dict(zip(symbols, w.tolist())),
            "cash_weight": float(cash_w),
            "estimated_cost_weight": float(est_cost),
            "cash_reserve_weight_floor": float(floor),
            "objective": obj,
            "status": "optimal",
            "max_constraint_violation": float(violation),
            "parameters": tcp.asdict(parameters),
        }

    def _numpy_optimize_iv_ntz_portfolio(
        *,
        symbols: list[str],
        current_weights: dict[str, float],
        selected: set[str],
        covariance: np.ndarray,
        budget_fraction: float = 1.0,
        fixed_weight: float = 0.0,
        cash_reserve: float = 0.05,
        parameters: tcp.AllocationParameters = tcp.PARAMETERS,
    ) -> dict[str, Any]:
        """Pure-NumPy solver matching Route B optimize_iv_ntz_portfolio."""
        n = len(symbols)
        if not n or not selected or budget_fraction <= 0:
            return {
                "model": tcp.ROUTE_B_MODEL_KEY,
                "weights": {s: 0.0 for s in symbols},
                "cash_weight": max(0.0, float(budget_fraction)),
                "estimated_cost_weight": 0.0,
                "cash_reserve_weight_floor": float(cash_reserve),
                "status": "cash",
                "parameters": tcp.asdict(parameters),
            }

        current = np.array([float(current_weights.get(s, 0.0)) for s in symbols], dtype=float)
        cov = np.asarray(covariance, dtype=float)
        if cov.shape != (n, n) or not all(np.isfinite(a).all() for a in (current, cov)):
            raise ValueError("invalid_portfolio_inputs")
        if (current < 0).any() or not 0 < budget_fraction <= 1.000001:
            raise ValueError("invalid_portfolio_budget")
        cov = 0.5 * (cov + cov.T)

        ix = [j for j, s in enumerate(symbols) if s in selected]
        if not ix:
            return {
                "model": tcp.ROUTE_B_MODEL_KEY,
                "weights": {s: 0.0 for s in symbols},
                "cash_weight": max(0.0, float(budget_fraction)),
                "estimated_cost_weight": 0.0,
                "cash_reserve_weight_floor": float(cash_reserve),
                "status": "cash",
                "parameters": tcp.asdict(parameters),
            }

        cost_rate = float(parameters.fee_rate + parameters.slippage_rate)
        exit_cost = cost_rate * float(current.sum())
        attainable_cash = max(0.0, (budget_fraction - exit_cost) / max(1.0 - exit_cost, 1e-12))
        floor = min(max(float(cash_reserve), 0.0), attainable_cash)
        gross_cap = max(0.0, float(parameters.max_gross_weight) - float(fixed_weight))
        target_gross = max(0.0, min(gross_cap, budget_fraction - floor))

        diag_sub = np.maximum(np.diag(cov[np.ix_(ix, ix)]), 1e-10)
        priority = 1.0 / np.sqrt(diag_sub)
        anchor = np.zeros(n, dtype=float)
        anchor[ix] = tcp._cap_redistribute(priority, cap=float(parameters.max_name_weight), gross=target_gross)

        upper = np.array([parameters.max_name_weight if s in selected else 0.0 for s in symbols], dtype=float)
        kappa = cost_rate / tcp.NTZ_HALF_WIDTH
        h_mat = float(parameters.risk_aversion) * cov + kappa * np.eye(n)
        h_mat = 0.5 * (h_mat + h_mat.T)

        eig_max = float(np.max(np.linalg.eigvalsh(h_mat))) if n > 0 else 0.0
        L = max(1e-4, eig_max)
        step = 1.0 / L

        lo_vec = np.zeros(n)
        init_cap = max(0.0, min(budget_fraction - floor, gross_cap))
        w = _project_box_sum(current.copy(), lo_vec, upper, init_cap)
        y = w.copy()
        t_k = 1.0

        for _ in range(600):
            grad = h_mat @ (y - anchor)
            z = y - step * grad
            diff = z - current
            thresh = step * cost_rate
            w_cand = current + np.sign(diff) * np.maximum(np.abs(diff) - thresh, 0.0)
            for _pass in range(3):
                est_c = cost_rate * float(np.sum(np.abs(w_cand - current)))
                eff_cap = max(
                    0.0,
                    min(
                        budget_fraction - est_c - floor * (1.0 - est_c),
                        gross_cap * (1.0 - est_c),
                    ),
                )
                eff_hi = upper * max(0.0, 1.0 - est_c)
                w_cand = _project_box_sum(w_cand, lo_vec, eff_hi, eff_cap)

            w_cand = np.clip(w_cand, 0.0, upper)
            w_cand[upper == 0] = 0.0
            delta = w_cand - w
            # Adaptive restart if gradient opposes momentum
            if float((y - w_cand) @ delta) > 0:
                t_next = 1.0
                y_next = w_cand.copy()
            else:
                t_next = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * t_k * t_k))
                y_next = w_cand + ((t_k - 1.0) / t_next) * delta

            if np.max(np.abs(delta)) < 1e-10:
                w = w_cand
                break
            w = w_cand
            y = y_next
            t_k = t_next

        # Exact constraint-preserving final polish via primal proximal step from w
        for _ in range(4):
            est_c = cost_rate * float(np.sum(np.abs(w - current)))
            eff_cap = max(
                0.0,
                min(
                    budget_fraction - est_c - floor * (1.0 - est_c),
                    gross_cap * (1.0 - est_c),
                ),
            )
            eff_hi = upper * max(0.0, 1.0 - est_c)
            w = _project_box_sum(w, lo_vec, eff_hi, eff_cap)

        w = np.clip(w, 0.0, upper)
        w[upper == 0] = 0.0
        est_cost, cash_w, violation = _constraint_violation(
            w, upper, current, budget_fraction, floor, gross_cap, cost_rate,
        )
        loss = 0.5 * float((w - anchor) @ h_mat @ (w - anchor)) + est_cost
        return {
            "model": tcp.ROUTE_B_MODEL_KEY,
            "weights": dict(zip(symbols, w.tolist())),
            "anchor": dict(zip(symbols, anchor.tolist())),
            "cash_weight": float(cash_w),
            "estimated_cost_weight": float(est_cost),
            "cash_reserve_weight_floor": float(floor),
            "objective": -loss,
            "status": "optimal",
            "max_constraint_violation": float(violation),
            "parameters": tcp.asdict(parameters),
        }

    tcp.optimize_transaction_cost_portfolio = _numpy_optimize_portfolio  # type: ignore[assignment]
    tcp.optimize_iv_ntz_portfolio = _numpy_optimize_iv_ntz_portfolio  # type: ignore[assignment]
    if "services.ashare_allocation" in sys.modules:
        alloc_mod = sys.modules["services.ashare_allocation"]
        alloc_mod.optimize_transaction_cost_portfolio = _numpy_optimize_portfolio  # type: ignore[attr-defined]
        alloc_mod.optimize_iv_ntz_portfolio = _numpy_optimize_iv_ntz_portfolio  # type: ignore[attr-defined]


def _fetch_eastmoney_fundamentals_direct(symbol: str, market: str = "a") -> Dict[str, Any]:
    """Direct Eastmoney HTTP fallback for fundamentals without akshare."""
    sym = str(symbol or "").strip().upper()
    market_norm = (market or "a").lower()
    is_hk = market_norm in {"hk", "h", "hongkong", "hong_kong"} or (sym.isdigit() and len(sym) == 5)

    if is_hk:
        secid = f"116.{sym.zfill(5)}"
    else:
        digits = "".join(ch for ch in sym if ch.isdigit())
        if len(digits) == 6:
            secid = f"{'1' if digits.startswith('6') else '0'}.{digits}"
        else:
            secid = f"0.{sym}"

    metrics: Dict[str, float] = {}
    sources: Dict[str, str] = {}
    warnings: List[str] = []

    try:
        resp = requests.get(
            "https://push2.eastmoney.com/api/qt/stock/get",
            params={
                "secid": secid,
                "fltt": 2,
                "fields": "f57,f58,f162,f167,f116,f117,f173,f184,f185,f186,f187,f188",
            },
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
            timeout=10,
        )
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}

        def _num(v: Any) -> Optional[float]:
            try:
                if v is None or v == "-":
                    return None
                f = float(v)
                return f if math.isfinite(f) else None
            except (TypeError, ValueError):
                return None

        pe = _num(data.get("f162"))
        pb = _num(data.get("f167"))
        roe = _num(data.get("f173"))
        rev_g = _num(data.get("f184"))
        prof_g = _num(data.get("f185"))
        gross_m = _num(data.get("f186"))
        net_m = _num(data.get("f187"))
        debt_r = _num(data.get("f188"))

        if pe is not None and pe > 0:
            metrics["pe_ttm"] = pe
            sources["pe_ttm"] = "eastmoney_direct:f162"
        if pb is not None and pb > 0:
            metrics["pb"] = pb
            sources["pb"] = "eastmoney_direct:f167"
        if roe is not None:
            metrics["roe_pct"] = roe / 100.0 if abs(roe) > 1.5 else roe
            sources["roe_pct"] = "eastmoney_direct:f173"
        if rev_g is not None:
            metrics["revenue_growth_pct"] = rev_g / 100.0
            sources["revenue_growth_pct"] = "eastmoney_direct:f184"
        if prof_g is not None:
            metrics["profit_growth_pct"] = prof_g / 100.0
            sources["profit_growth_pct"] = "eastmoney_direct:f185"
        if gross_m is not None:
            metrics["gross_margin_pct"] = gross_m / 100.0
            sources["gross_margin_pct"] = "eastmoney_direct:f186"
        if net_m is not None:
            metrics["net_margin_pct"] = net_m / 100.0
            sources["net_margin_pct"] = "eastmoney_direct:f187"
        if debt_r is not None:
            metrics["debt_to_assets_pct"] = debt_r / 100.0
            sources["debt_to_assets_pct"] = "eastmoney_direct:f188"
    except Exception as exc:
        warnings.append(f"eastmoney_direct_failed:{type(exc).__name__}")

    return {
        "symbol": sym,
        "market": market_norm,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "metrics": metrics,
        "metric_sources": sources,
        "warnings": warnings,
        "source": "eastmoney_direct",
    }


def _install_fundamental_fallback() -> None:
    import utils.fundamental_data as fd

    orig_fetch = fd.fetch_fundamental_snapshot

    def _wrapped_fetch(symbol: str, market: str = "a") -> Dict[str, Any]:
        snap: Dict[str, Any] = {}
        try:
            snap = orig_fetch(symbol, market)
        except Exception:
            snap = {}
        if snap and snap.get("metrics"):
            return snap
        direct = _fetch_eastmoney_fundamentals_direct(symbol, market)
        if direct.get("metrics"):
            return direct
        return snap or direct

    fd.fetch_fundamental_snapshot = _wrapped_fetch  # type: ignore[assignment]


def _config_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "market_monitor_config.json"


def _snapshot_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "resolved_snapshot.json"


def _committee_cache_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "committee_results_cache.json"


def _selection_cache_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "selection_cache.json"


def _news_cache_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "news_cache.json"


def _alert_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "entry_exit_alert_state.json"


def _behavioral_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "behavioral_factor_state.json"


def _hk_spatio_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "hk_spatio_factor_state.json"


def _allocation_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "ashare_allocation_state.json"


def _shadow_p7_alloc_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "shadow_p7_allocation_state.json"


def _shadow_p7_factor_state_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "shadow_p7_behavioral_factor_state.json"


def _shadow_p7_tracker_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "shadow_p7_ab_tracker.json"


def _shadow_p7_report_md_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "route_b_vs_p7_4week_report.md"


def _shadow_p7_report_json_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "route_b_vs_p7_4week_report.json"


def _sector_cache_path() -> Path:
    assert _DATA_DIR is not None
    return _DATA_DIR / "sector_cache.json"


def _safe_num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _normalize_symbol_market(symbol: str, market: str = "") -> tuple[str, str]:
    raw = str(symbol or "").strip().upper()
    mkt = str(market or "").strip().lower()
    if raw.endswith(".HK"):
        raw = raw[:-3].zfill(5)
        mkt = "hk"
    elif raw.endswith((".SS", ".SH", ".SZ")):
        raw = raw[:-3]
        mkt = "a"
    elif raw.startswith(("SH", "SZ")) and len(raw) == 8 and raw[2:].isdigit():
        raw = raw[2:]
        mkt = "a"
    if not mkt:
        mkt = "hk" if (raw.isdigit() and len(raw) == 5) else "a"
    elif mkt in {"h", "hongkong", "hong_kong", "港股"}:
        mkt = "hk"
    elif mkt in {"cn", "ashare", "a股"}:
        mkt = "a"
    if mkt == "hk" and raw.isdigit() and len(raw) < 5:
        raw = raw.zfill(5)
    return raw, mkt


def _load_config_dict() -> Dict[str, Any]:
    path = _config_path()
    default_cfg: Dict[str, Any] = {
        "total_assets": 0.0,
        "cash": 0.0,
        "t2_pending_cash": 0.0,
        "trading_mode": os.getenv("INVEST_TRADING_MODE", "active_profit"),
        "ashare_allocation_model": "ashare_e30_cv_iv_v1",
        "ashare_shadow_model": "ashare_transaction_cost_regularized_v1",
        "ashare_shadow_cycles": 4,
        "holdings": [],
        "watchlist": [],
    }
    if not path.exists():
        path.write_text(json.dumps(default_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return default_cfg
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_cfg
        data.setdefault("holdings", [])
        data.setdefault("watchlist", [])
        data.setdefault("cash", 0.0)
        data.setdefault("t2_pending_cash", 0.0)
        data.setdefault("total_assets", 0.0)
        data.setdefault("ashare_allocation_model", "ashare_e30_cv_iv_v1")
        data.setdefault("ashare_shadow_model", "ashare_transaction_cost_regularized_v1")
        data.setdefault("ashare_shadow_cycles", 4)
        return data
    except Exception:
        return default_cfg


def _save_config_dict(cfg: Dict[str, Any]) -> None:
    from utils.safe_persistence import atomic_write_json

    atomic_write_json(_config_path(), cfg)


def _ensure_mobile_outbox_table(conn: Any) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mobile_outbox (
               op_id TEXT PRIMARY KEY,
               device_seq INTEGER NOT NULL,
               op_type TEXT NOT NULL,
               base_account_version INTEGER NOT NULL,
               server_id TEXT NOT NULL DEFAULT '',
               ledger_epoch TEXT NOT NULL,
               payload_json TEXT NOT NULL,
               request_hash TEXT NOT NULL,
               status TEXT NOT NULL DEFAULT 'PENDING',
               error_code TEXT,
               error_message TEXT,
               server_seq INTEGER,
               server_trade_id INTEGER,
               retry_count INTEGER NOT NULL DEFAULT 0,
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL
           )"""
    )
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(mobile_outbox)").fetchall()}
    if "server_id" not in cols:
        conn.execute("ALTER TABLE mobile_outbox ADD COLUMN server_id TEXT NOT NULL DEFAULT ''")
    # P0-E: Immediately quarantine any migrated PENDING/SENDING rows missing desktop identity
    conn.execute(
        """UPDATE mobile_outbox
           SET status = 'CONFLICT',
               error_code = 'EPOCH_MISMATCH',
               error_message = '检测到旧版本迁移且缺少桌面端来源的待推送记录，请核对最新账本后决定是否放弃'
           WHERE status IN ('PENDING', 'SENDING')
             AND (COALESCE(TRIM(server_id), '') = '' OR COALESCE(TRIM(ledger_epoch), '') = '')"""
    )
    conn.commit()


def _open_ledger():
    from db.account_ledger import AccountLedger

    assert _DATA_DIR is not None
    ledger = AccountLedger(db_path=str(_DATA_DIR / "accounts.db"))
    _ensure_mobile_outbox_table(ledger.conn)
    # Bind sync_to_config_and_snapshot so any ledger mutation updates Android's _DATA_DIR files
    def _android_sync() -> None:
        try:
            if _config_path().exists():
                ledger._publish_account_views(_config_path(), _snapshot_path())
        except Exception as exc:
            log.warning("Android ledger sync failed: %s", exc)

    ledger.sync_to_config_and_snapshot = _android_sync  # type: ignore[method-assign]
    return ledger


def init_phone_env(
    data_dir: str,
    trading_mode: str = "active_profit",
    decision_mode: str = "algorithm_only",
    llm_api_key: str = "",
    llm_model: str = "gemini-2.5-pro",
    llm_base_url: str = "",
) -> str:
    """Initialize Chaquopy environment variables, storage paths, and runtime shims."""
    global _DATA_DIR, _INITIALIZED

    _ensure_project_root_on_path()
    _DATA_DIR = Path(data_dir)
    _DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Disable server proxy paths in utils.akshare_data and utils.fundamental_data
    os.environ["INVEST_RUNNING_ON_PHONE"] = "0"
    os.environ.pop("INVEST_SERVER_IP", None)
    os.environ.pop("INVEST_SERVER_PORT", None)
    os.environ["INVEST_NEWS_BROWSER_SOURCES"] = "0"
    os.environ["INVEST_DATA_DIR"] = str(_DATA_DIR)

    from jobs.trading_mode import normalize_trading_mode
    from core.decision_mode import normalize_decision_mode

    norm_trading = normalize_trading_mode(trading_mode)
    norm_decision = normalize_decision_mode(decision_mode)
    os.environ["INVEST_TRADING_MODE"] = norm_trading
    os.environ["INVEST_COMMITTEE_MODE"] = norm_decision

    if llm_api_key:
        os.environ["LLM_API_KEY"] = llm_api_key
    else:
        os.environ.pop("LLM_API_KEY", None)
    os.environ["LLM_MODEL"] = llm_model or "gemini-2.5-pro"
    if llm_base_url:
        os.environ["LLM_BASE_URL"] = llm_base_url
    else:
        os.environ.pop("LLM_BASE_URL", None)
    os.environ["LLM_PROVIDER"] = "gemini" if "gemini" in (llm_model or "").lower() else "deepseek"

    _install_exchange_calendars_shim()
    _install_portfolio_solver_fallback()

    # Point SQLite stores to writable Android data_dir before/after importing modules
    import db.market_store as market_store
    market_store.DB_PATH = str(_DATA_DIR / "market_data.db")

    import db.account_ledger as account_ledger
    account_ledger.DB_PATH = str(_DATA_DIR / "accounts.db")

    import utils.akshare_data as ak_data
    if getattr(ak_data._STORE, "db_path", "") != os.path.abspath(market_store.DB_PATH):
        ak_data._STORE = market_store.MarketStore()

    import utils.exchange_fee as ex_fee
    if getattr(ex_fee._STORE, "db_path", "") != os.path.abspath(market_store.DB_PATH):
        ex_fee._STORE = market_store.MarketStore()

    import utils.fundamental_data as fund_data
    fund_data.FUNDAMENTAL_CACHE_DIR = _DATA_DIR / "fundamentals_cache"
    if not _INITIALIZED:
        _install_fundamental_fallback()

    import jobs.market_monitor_common as mm_common
    mm_common.REPORT_DIR = _DATA_DIR / "market_monitor"
    mm_common.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    mm_common.CONFIG_PATH = _config_path()
    mm_common.ENTRY_EXIT_ALERT_STATE_PATH = _alert_state_path()
    mm_common.LATEST_WINDOW_PATH = _snapshot_path()
    mm_common.ACTION_EMAIL_STATE_PATH = _DATA_DIR / "action_email_state.json"

    import jobs.market_monitor_entry_exit as mm_ee
    mm_ee.ENTRY_EXIT_ALERT_STATE_PATH = _alert_state_path()

    import jobs.market_monitor_snapshot as mm_snap
    mm_snap.LATEST_WINDOW_PATH = _snapshot_path()
    mm_snap.REPORT_DIR = mm_common.REPORT_DIR
    mm_snap.SECTOR_CACHE_PATH = _sector_cache_path()

    import jobs.market_monitor_runtime as mm_rt
    mm_rt.SECTOR_CACHE_PATH = _sector_cache_path()

    import utils.phone_committee as pc
    pc.CACHE_DIR = _DATA_DIR / "committee_cache"

    import services.ashare_allocation as alloc_svc
    alloc_svc.STATE_PATH = _allocation_state_path()
    if not hasattr(alloc_svc, "_orig_load_monitor_config_for_phone"):
        alloc_svc._orig_load_monitor_config_for_phone = alloc_svc._load_monitor_config  # type: ignore[attr-defined]
    orig_alloc_loader = alloc_svc._orig_load_monitor_config_for_phone  # type: ignore[attr-defined]
    alloc_svc._load_monitor_config = (  # type: ignore[assignment]
        lambda config=None, _orig=orig_alloc_loader: config
        if config is not None
        else (_load_config_dict() if _DATA_DIR is not None else _orig(None))
    )

    import services.shadow_p7_tracker as shadow_svc
    shadow_svc.SHADOW_P7_ALLOC_STATE_PATH = _shadow_p7_alloc_state_path()
    shadow_svc.SHADOW_P7_FACTOR_STATE_PATH = _shadow_p7_factor_state_path()
    shadow_svc.SHADOW_P7_TRACKER_PATH = _shadow_p7_tracker_path()
    shadow_svc.REPORT_MD_PATH = _shadow_p7_report_md_path()
    shadow_svc.REPORT_JSON_PATH = _shadow_p7_report_json_path()

    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        if not _is_paired_mirror(ledger):
            ledger.ensure_initialized(cfg)
    finally:
        ledger.close()

    _INITIALIZED = True
    return json.dumps({"success": True, "data_dir": str(_DATA_DIR)}, ensure_ascii=False)


def _require_init() -> None:
    if not _INITIALIZED or _DATA_DIR is None:
        raise RuntimeError("phone_engine not initialized; call init_phone_env first")


def _load_sector_mapping() -> Dict[str, str]:
    from jobs.market_monitor_runtime import load_sector_cache_mapping

    return load_sector_cache_mapping(_sector_cache_path())


def _is_paired_mirror(ledger: Any) -> bool:
    row = ledger.conn.execute(
        "SELECT value FROM sync_metadata WHERE key = 'desktop_server_id'"
    ).fetchone()
    return bool(row and str(row["value"] or "").strip())


def _write_mode_or_raise(ledger: Any) -> str:
    """Return 'standalone' or 'outbox' when paired with mobile_sync; raise if paired readonly."""
    if not _is_paired_mirror(ledger):
        return "standalone"
    role_row = ledger.conn.execute(
        "SELECT value FROM sync_metadata WHERE key = 'desktop_device_role'"
    ).fetchone()
    role = str(role_row["value"] if role_row else "mobile_readonly").strip().lower()
    if role in {"mobile_sync", "mobile_rw"}:
        return "outbox"
    raise PermissionError(
        "当前已配对桌面端（只读镜像），请在桌面端操作，或先在设置中解除配对。"
    )


def _require_local_write_allowed(ledger: Any) -> None:
    if _is_paired_mirror(ledger):
        raise PermissionError(
            "配对模式下禁止直接覆盖本地持仓或重置配置，请通过交易记账或桌面端操作。"
        )


def _enqueue_mobile_outbox_op(
    ledger: Any,
    *,
    op_type: str,
    payload: Dict[str, Any],
    op_id: str = "",
    expected_base_version: Optional[int] = None,
    expected_server_id: str = "",
    expected_ledger_epoch: str = "",
) -> Dict[str, Any]:
    import hashlib
    import uuid

    op_id_clean = str(op_id or "").strip() or uuid.uuid4().hex
    now_str = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
    payload_str = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    req_hash = hashlib.sha256(
        json.dumps({"op_type": op_type, "payload": payload}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    with ledger._lock:
        ledger.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = ledger.conn.cursor()
            kv = _read_sync_kv(ledger.conn)
            server_id = kv.get("desktop_server_id", "").strip()
            ledger_epoch = kv.get("desktop_ledger_epoch", "").strip()
            acct_row = cur.execute(
                "SELECT version FROM accounts WHERE account = 'real'"
            ).fetchone()
            cur_mirror_ver = int(kv.get("desktop_account_version") or (acct_row["version"] if acct_row else 1) or 1)
            # P1-7: Validate CORRECT_CASH identity & version BEFORE duplicate op_id resolution
            if op_type == "CORRECT_CASH":
                if (
                    expected_base_version is None
                    or int(expected_base_version) <= 0
                    or not str(expected_server_id or "").strip()
                    or not str(expected_ledger_epoch or "").strip()
                    or not server_id
                    or not ledger_epoch
                ):
                    raise ValueError("缺少有效的桌面账本身份或版本号，请刷新设置页核对最新资金后再提交")
                if (
                    str(expected_server_id).strip() != server_id
                    or str(expected_ledger_epoch).strip() != ledger_epoch
                    or int(expected_base_version) != cur_mirror_ver
                ):
                    raise ValueError(
                        f"桌面账本版本或世代已变更 (v{cur_mirror_ver} / {ledger_epoch[:8]})，请刷新界面核对最新资金后再提交"
                    )
                base_ver = int(expected_base_version)
            elif expected_base_version is not None and int(expected_base_version) > 0:
                if int(expected_base_version) != cur_mirror_ver:
                    raise ValueError(
                        f"账户版本已变更 ({cur_mirror_ver} != {int(expected_base_version)})，请刷新界面核对最新金额后再提交"
                    )
                base_ver = int(expected_base_version)
            else:
                base_ver = cur_mirror_ver
            existing = cur.execute(
                "SELECT * FROM mobile_outbox WHERE op_id = ?",
                (op_id_clean,),
            ).fetchone()
            if existing is not None:
                if str(existing["request_hash"]) != req_hash:
                    raise ValueError("同一 op_id 携带了不一致的离线操作参数")
                ledger.conn.commit()
                return {
                    "op_id": op_id_clean,
                    "device_seq": int(existing["device_seq"]),
                    "status": str(existing["status"]),
                    "duplicate": True,
                }
            next_seq = int(kv.get("mobile_device_seq") or 0) + 1
            cur.execute(
                "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('mobile_device_seq', ?)",
                (str(next_seq),),
            )
            cur.execute(
                """INSERT INTO mobile_outbox
                   (op_id, device_seq, op_type, base_account_version, server_id, ledger_epoch,
                    payload_json, request_hash, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
                (
                    op_id_clean,
                    next_seq,
                    op_type,
                    base_ver,
                    server_id,
                    ledger_epoch,
                    payload_str,
                    req_hash,
                    now_str,
                    now_str,
                ),
            )
            ledger.conn.commit()
            return {
                "op_id": op_id_clean,
                "device_seq": next_seq,
                "base_account_version": base_ver,
                "server_id": server_id,
                "ledger_epoch": ledger_epoch,
                "status": "PENDING",
                "duplicate": False,
            }
        except Exception:
            ledger.conn.rollback()
            raise


def _load_real_stocks_and_summary(ledger: Any, cfg: Dict[str, Any]):
    from db.account_ledger import REAL_ACCOUNT
    from jobs.market_monitor_runtime import _sync_config_account_fields, apply_sector_cache_to_stocks

    if not _is_paired_mirror(ledger):
        ledger.ensure_initialized(cfg)
    account_stocks = ledger.stocks_for_committee_input(cfg, account=REAL_ACCOUNT)
    synced_cfg = _sync_config_account_fields(cfg, account_stocks)
    sector_map = _load_sector_mapping()
    holdings = apply_sector_cache_to_stocks(list(synced_cfg.get("holdings") or []), sector_map)
    watchlist = apply_sector_cache_to_stocks(list(synced_cfg.get("watchlist") or []), sector_map)

    summary = ledger.account_summary(REAL_ACCOUNT)
    cash = float(summary.get("cash_cny", synced_cfg.get("cash", 0.0)) or 0.0)
    t2_pending = float(summary.get("t2_pending_cash_cny", synced_cfg.get("t2_pending_cash", 0.0)) or 0.0)
    total_assets = float(synced_cfg.get("total_assets", 0.0) or 0.0)
    return synced_cfg, holdings, watchlist, cash, t2_pending, total_assets


def _compute_live_total_assets(
    holdings: List[Dict[str, Any]],
    cash: float,
    t2_pending: float,
    prices: Dict[str, Dict[str, Any]],
    fallback_total: float,
) -> float:
    mv = 0.0
    for h in holdings:
        sym = str(h.get("symbol") or "").upper()
        units = _safe_num(h.get("units"))
        if units <= 0:
            continue
        p_info = prices.get(sym) or {}
        px = _safe_num(p_info.get("price"), _safe_num(h.get("cost")))
        if px > 0:
            mv += units * px
    computed = max(0.0, cash) + max(0.0, t2_pending) + mv
    return round(computed, 2) if computed > 0 else round(fallback_total, 2)


def _read_committee_results_cache() -> Dict[str, Dict[str, Any]]:
    path = _committee_cache_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        out: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, str):
                    try:
                        out[k.upper()] = json.loads(v)
                    except Exception:
                        pass
                elif isinstance(v, dict):
                    out[k.upper()] = v
        return out
    except Exception:
        return {}


def _save_committee_results_cache(results_by_symbol: Dict[str, Dict[str, Any]]) -> None:
    from utils.safe_persistence import atomic_write_json

    serialized = {
        sym.upper(): json.dumps(val, ensure_ascii=False)
        for sym, val in results_by_symbol.items()
    }
    atomic_write_json(_committee_cache_path(), serialized)


def _update_shadow_p7_mtm_local(
    prices: Dict[str, Dict[str, Any]],
    holdings: List[Dict[str, Any]],
    cash: float,
    t2_pending: float,
) -> None:
    """Lightweight mark-to-market update for today's Shadow P7 curve during 3-minute price refreshes."""
    tracker_path = _shadow_p7_tracker_path()
    if not tracker_path.exists():
        return
    try:
        from services.shadow_p7_tracker import (
            _portfolio_equity_with_status,
            _valuation_session,
        )
        from utils.market_data_provider import fetch_prices, quote_is_stale
        from utils.safe_persistence import atomic_write_json

        state = json.loads(tracker_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not state.get("initialized") or state.get("invalidated_reason"):
            return

        now = datetime.now(_SHANGHAI_TZ)
        session = _valuation_session(now)
        mtm_prices = dict(prices)

        shadow_holdings = list(state.get("shadow_holdings") or [])
        extra_syms = [
            str(h.get("symbol") or "").upper()
            for h in shadow_holdings
            if _safe_num(h.get("units")) > 0 and str(h.get("symbol") or "").upper() not in mtm_prices
        ]
        if extra_syms:
            try:
                fetched = fetch_prices(extra_syms)
                if isinstance(fetched, dict):
                    mtm_prices.update({str(k).upper(): v for k, v in fetched.items()})
            except Exception:
                pass

        last_known = {
            str(k).upper(): _safe_num(v)
            for k, v in (state.get("last_known_prices") or {}).items()
            if _safe_num(v) > 0
        }
        for sym, info in mtm_prices.items():
            if isinstance(info, dict) and not quote_is_stale(info, now=now, require_timestamp=False):
                px = _safe_num(info.get("price"))
                if px > 0:
                    last_known[str(sym).upper()] = px
        state["last_known_prices"] = last_known

        live_eq, live_missing = _portfolio_equity_with_status(
            holdings, cash, t2_pending, mtm_prices, last_known_prices=last_known, now=now,
        )
        shadow_eq, shadow_missing = _portfolio_equity_with_status(
            shadow_holdings,
            _safe_num(state.get("shadow_cash")),
            _safe_num(state.get("shadow_pending_cash")),
            mtm_prices,
            last_known_prices=last_known,
            now=now,
        )
        missing_all = sorted(set(live_missing) | set(shadow_missing))
        daily_nav = state.setdefault("daily_nav", {})
        existing_entry = daily_nav.get(session)
        nav_complete = len(missing_all) == 0
        # Never overwrite an already complete session snapshot with an incomplete quote tick
        if isinstance(existing_entry, dict) and not existing_entry.get("incomplete") and not nav_complete:
            return

        init_eq = max(1e-6, _safe_num(state.get("initial_equity"), live_eq))
        daily_nav[session] = {
            "live_equity": round(live_eq, 2),
            "shadow_equity": round(shadow_eq, 2),
            "live_return_pct": round((live_eq / init_eq - 1.0) * 100.0, 4),
            "shadow_return_pct": round((shadow_eq / init_eq - 1.0) * 100.0, 4),
            "incomplete": bool(existing_entry.get("incomplete", True)) if isinstance(existing_entry, dict) and not nav_complete else (not nav_complete),
            "missing_price_symbols": missing_all,
            "updated_at": now.isoformat(timespec="seconds"),
        }
        atomic_write_json(tracker_path, state)
    except Exception as exc:
        log.debug("Shadow P7 MTM refresh skipped: %s", exc)


def refresh_prices_local() -> str:
    """Fast 3-minute local price refresh + live entry/exit trigger evaluation."""
    _require_init()
    from jobs.market_monitor_entry_exit import update_entry_exit_alert_state
    from jobs.market_monitor_snapshot import build_monitor_window_snapshot
    from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode
    from utils.market_data_provider import fetch_prices
    from utils.safe_persistence import atomic_write_json

    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        synced_cfg, holdings, watchlist, cash, t2_pending, fallback_total = _load_real_stocks_and_summary(ledger, cfg)
        all_stocks = holdings + watchlist
        all_symbols = [str(s["symbol"]).upper() for s in all_stocks if s.get("symbol")]

        prices_raw = fetch_prices(all_symbols) if all_symbols else {}
        prices = {str(k).upper(): v for k, v in prices_raw.items()}
        total_assets = _compute_live_total_assets(holdings, cash, t2_pending, prices, fallback_total)

        # Update dynamic position_pct based on live market value
        for s in all_stocks:
            sym = str(s.get("symbol") or "").upper()
            units = _safe_num(s.get("units"))
            px = _safe_num((prices.get(sym) or {}).get("price"), _safe_num(s.get("cost")))
            if units > 0 and px > 0 and total_assets > 0:
                s["position_pct"] = round(units * px / total_assets * 100.0, 4)

        cached_results = _read_committee_results_cache()
        existing_snap: Dict[str, Any] = {}
        if _snapshot_path().exists():
            try:
                existing_snap = json.loads(_snapshot_path().read_text(encoding="utf-8"))
            except Exception:
                existing_snap = {}
        existing_rows = {
            str(r.get("symbol") or "").upper(): r
            for r in (existing_snap.get("rows") or [])
            if isinstance(r, dict) and r.get("symbol")
        }

        # Build results list combining cached committee output + existing snapshot metadata
        results: List[Dict[str, Any]] = []
        for s in all_stocks:
            sym = str(s.get("symbol") or "").upper()
            cached = cached_results.get(sym)
            if cached and cached.get("success"):
                results.append(cached)
            elif sym in existing_rows:
                er = existing_rows[sym]
                op = er.get("operation") or {}
                fund = er.get("fundamental") or {}
                tech = er.get("technical") or {}
                results.append({
                    "success": bool(er.get("success", True)),
                    "symbol": sym,
                    "name": s.get("name") or er.get("name") or sym,
                    "market": s.get("market") or er.get("market") or "a",
                    "sector": s.get("sector") or er.get("sector") or "",
                    "industry": s.get("industry") or er.get("industry") or "",
                    "verdict": op.get("verdict") or "HOLD",
                    "confidence": op.get("confidence") or 0.5,
                    "suggested_alloc_cny": op.get("suggested_alloc_cny") or 0.0,
                    "entry_exit_points": er.get("entry_exit_points") or {},
                    "right_side_trend_gate": er.get("right_side_trend_gate") or {},
                    "behavioral_factor": er.get("behavioral_factor") or {},
                    "hk_spatio_factor": er.get("hk_spatio_factor") or {},
                    "portfolio_optimizer": er.get("portfolio_optimizer") or {},
                    "fundamental_model": fund.get("model") or "",
                    "fundamental_score": fund.get("score") or 50.0,
                    "fundamental_coverage": fund.get("coverage") or 0.0,
                    "fundamental_anchor_multiplier": fund.get("anchor_multiplier") or 1.0,
                    "regime": tech.get("regime") or "",
                    "quant_view": tech.get("quant_view") or "",
                    "buy_signal_backtest": er.get("buy_signal_backtest") or {},
                    "decision_synthesis": er.get("decision_synthesis") or {},
                })
            else:
                results.append({
                    "success": True,
                    "symbol": sym,
                    "name": s.get("name") or sym,
                    "market": s.get("market") or "a",
                    "sector": s.get("sector") or "",
                    "industry": s.get("industry") or "",
                    "verdict": "HOLD",
                    "confidence": 0.5,
                    "suggested_alloc_cny": 0.0,
                    "entry_exit_points": {},
                })

        holding_symbols = {
            str(h.get("symbol") or "").upper()
            for h in holdings
            if _safe_num(h.get("units")) > 0 or _safe_num(h.get("position_pct")) > 0
        }
        confirmed_alerts, watch_rows = update_entry_exit_alert_state(
            results=results,
            prices=prices,
            holding_symbols=holding_symbols,
            stocks=all_stocks,
            state_path=_alert_state_path(),
        )

        # Preserve prior actionable rows for symbols that still match
        prev_actionable = list(existing_snap.get("actionable") or [])
        trading_mode = normalize_trading_mode(synced_cfg.get("trading_mode", DEFAULT_TRADING_MODE))
        now_time = datetime.now(_SHANGHAI_TZ).strftime("%H:%M")

        snapshot = build_monitor_window_snapshot(
            round_time=now_time,
            results=results,
            actionable=prev_actionable,
            prices=prices,
            stocks=all_stocks,
            entry_exit_watch=watch_rows,
            entry_exit_alerts=confirmed_alerts,
            suppressed_alerts=[],
            cash=cash,
            total_assets=total_assets,
            t2_pending_cash=t2_pending,
            trading_mode=trading_mode,
            monitor_action_email_enabled=False,
        )
        from services.ashare_allocation import active_model_key, shadow_model_key
        snapshot["allocation_model"] = active_model_key(synced_cfg)
        snapshot["shadow_model"] = shadow_model_key(synced_cfg)
        if not _is_paired_mirror(ledger):
            _update_shadow_p7_mtm_local(prices, holdings, cash, t2_pending)
        atomic_write_json(_snapshot_path(), snapshot)
        return json.dumps(
            {"success": True, "snapshot": snapshot, "confirmed_alerts": confirmed_alerts},
            ensure_ascii=False,
        )
    except Exception as exc:
        log.exception("refresh_prices_local failed: %s", exc)
        return json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
    finally:
        ledger.close()


def _analyze_symbol_local(
    *,
    stock: Dict[str, Any],
    all_holdings: List[Dict[str, Any]],
    price_info: Dict[str, Any],
    total_assets: float,
    cash: float,
    t2_pending: float,
    behavioral_factor: Optional[Dict[str, Any]] = None,
    hk_spatio_factor: Optional[Dict[str, Any]] = None,
    portfolio_decision: Optional[Dict[str, Any]] = None,
    max_debate_rounds: int = 2,
    news_brief: str = "",
) -> Dict[str, Any]:
    """Run full desktop-synced decision pipeline locally for a single symbol."""
    t0 = datetime.now()
    symbol, market = _normalize_symbol_market(str(stock.get("symbol") or ""), str(stock.get("market") or ""))
    name = str(stock.get("name") or price_info.get("name") or symbol)
    sector = str(stock.get("sector") or "")
    industry = str(stock.get("industry") or sector)
    position_pct = _safe_num(stock.get("position_pct"))
    target_position_pct = stock.get("target_position_pct", stock.get("target_pct"))
    cost = _safe_num(stock.get("cost"))
    min_lot_size = int(_safe_num(stock.get("min_lot_size"), 100) or 100)
    if symbol.startswith(("688", "689")) and position_pct == 0:
        min_lot_size = max(min_lot_size, 200)

    current_price = _safe_num(price_info.get("price"))
    change_pct = _safe_num(price_info.get("change_pct"))

    from core.decision_mode import ALGORITHM_ONLY, normalize_decision_mode
    resolved_decision_mode = normalize_decision_mode(
        os.getenv("INVEST_COMMITTEE_MODE", ALGORITHM_ONLY), market=market
    )
    # Force algorithm_only if LLM mode requested without API key
    if resolved_decision_mode != ALGORITHM_ONLY and not (os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY")):
        resolved_decision_mode = ALGORITHM_ONLY
    algorithm_only = resolved_decision_mode == ALGORITHM_ONLY

    from utils.akshare_data import get_history_data, analyze_multi_timeframe, get_macro_data
    from utils.market_metrics import compute_metrics
    from core.regime import format_regime_brief

    if current_price <= 0:
        try:
            df_short = get_history_data(symbol, "5d")
            if df_short is not None and not df_short.empty:
                current_price = float(df_short["Close"].iloc[-1])
        except Exception:
            pass

    df_2y = get_history_data(symbol, "2y")
    tech_report = ""
    metrics: Dict[str, Any] = {}
    if df_2y is not None and not df_2y.empty:
        tech_report = analyze_multi_timeframe(df_2y, symbol)
        metrics = compute_metrics(df_2y)

    if not metrics or metrics.get("ma20") is None:
        market_data = "市场数据暂缺（历史K线为空）"
        regime_brief = "无技术判定（数据为空）"
        macro_data_str = ""
    else:
        regime_brief = format_regime_brief(metrics, symbol=symbol)
        macro_data_str = get_macro_data()
        market_data = f"{macro_data_str}\n\n--- 技术分析 ---\n{tech_report}\n\n--- REGIME ---\n{regime_brief}"

    # Fundamentals (direct Eastmoney fallback enabled)
    from core.fundamental_model import assess_fundamentals
    from utils.fundamental_data import get_fundamental_snapshot

    fundamental_snapshot = get_fundamental_snapshot(symbol, market)
    auto_fundamentals = fundamental_snapshot.get("metrics", {})
    merged_fundamentals = {**auto_fundamentals, **(stock.get("fundamentals") or {})}
    fundamental_assessment = assess_fundamentals(
        symbol=symbol,
        name=name,
        sector=sector,
        industry=industry,
        market=market,
        metrics=merged_fundamentals,
    )
    fundamental_brief = fundamental_assessment.summary_text()
    fundamental_brief += f"\nDATA_SOURCE: {fundamental_snapshot.get('source', 'local')} metrics={len(auto_fundamentals)}"
    market_data += f"\n\n--- FUNDAMENTAL MODEL ---\n{fundamental_brief}"

    # Factor assessments
    behavioral_assessment = None
    hk_spatio_assessment = None
    if market == "a":
        from core.ashare_behavioral_factor import AShareBehavioralAssessment, assess_single_behavioral_history
        if behavioral_factor:
            behavioral_assessment = AShareBehavioralAssessment.from_mapping(behavioral_factor)
        if behavioral_assessment is None and df_2y is not None and not df_2y.empty:
            behavioral_assessment = assess_single_behavioral_history(symbol, df_2y)
        if behavioral_assessment is not None:
            market_data += behavioral_assessment.audit_text()
    elif market == "hk":
        from core.hk_spatio_temporal_factor import (
            HKSpatioTemporalAssessment,
            assess_single_hk_spatio_history,
            normalize_hk_symbol,
        )
        if hk_spatio_factor:
            hk_spatio_assessment = HKSpatioTemporalAssessment.from_mapping(hk_spatio_factor)
        if hk_spatio_assessment is None and df_2y is not None and not df_2y.empty:
            hk_spatio_assessment = assess_single_hk_spatio_history(normalize_hk_symbol(symbol), df_2y)
        if hk_spatio_assessment is not None:
            market_data += hk_spatio_assessment.audit_text()

    if news_brief:
        macro_data_str = f"{macro_data_str}\n\n## 当前新闻\n{news_brief}".strip()

    if algorithm_only:
        macro_view = (
            "ALGORITHM_ONLY_MACRO: 未调用LLM宏观角色；"
            "本轮只使用价格、对应市场因子、基本面、regime和交易约束。"
        )
        if news_brief:
            macro_view += f"\nNEWS_BRIEF_USED_AS_TEXT_ONLY:\n{news_brief[:800]}"
    else:
        from core.committee import run_macro_view
        macro_view = run_macro_view(macro_data_str)

    # Portfolio summary
    safe_total = max(total_assets, 1.0)
    lines = [
        "## 投资组合概览",
        f"- 总资产约: ¥{total_assets:,.0f}",
        f"- 可用现金: ¥{cash:,.0f} ({cash / safe_total * 100:.1f}%)",
        f"- 持仓数: {len(all_holdings) + (1 if position_pct > 0 else 0)} 只",
        "",
        "### 当前持仓明细",
        f"- **{name}** ({symbol}): 仓位 {position_pct:.1f}%, 成本 ¥{cost:.2f}, 现价 ¥{current_price or 'N/A'}, 集中度 {position_pct:.1f}%",
    ]
    for h in all_holdings:
        lines.append(
            f"- {h.get('name', h.get('symbol'))} ({h.get('symbol')}): "
            f"仓位 {_safe_num(h.get('weight_pct')):.1f}%, 成本 ¥{_safe_num(h.get('cost')):.2f}"
        )
    portfolio_summary = "\n".join(lines) + f"\n\n### 基本面数学模型锚点\n{fundamental_brief}"

    from core.committee import CommitteeReport, run_wealth_context_view
    wealth_context = run_wealth_context_view(None, cash)
    asset = {"symbol": symbol, "display_name": name}

    if algorithm_only:
        factor_line = "A股行为因子: unavailable"
        if behavioral_assessment is not None:
            factor_line = (
                f"A股行为因子: score={behavioral_assessment.score:.2f} "
                f"selected={str(behavioral_assessment.selected).lower()} "
                f"target_weight={behavioral_assessment.target_weight_pct:.2f}% "
                f"low_confidence={str(behavioral_assessment.low_confidence).lower()}"
            )
        elif hk_spatio_assessment is not None:
            factor_line = (
                f"港股时空动量: score={hk_spatio_assessment.score:.2f} "
                f"selected={str(hk_spatio_assessment.selected).lower()} "
                f"target_weight={hk_spatio_assessment.target_weight_pct:.2f}% "
                f"low_confidence={str(hk_spatio_assessment.low_confidence).lower()}"
            )
        report = CommitteeReport(
            asset=asset,
            macro_view=macro_view,
            wealth_context_view=wealth_context,
            quant_view=f"ALGORITHM_ONLY_QUANT: 未调用LLM量化角色。\n{regime_brief}\n{factor_line}",
            risk_view=(
                f"ALGORITHM_ONLY_RISK: 未调用LLM风控角色。\n"
                f"position_pct={position_pct:.2f}% available_cash={cash:.2f} t2_pending={t2_pending:.2f}"
            ),
            cio_memo=(
                "[ALGORITHM_ONLY_MODE]\nVERDICT: HOLD\nCONFIDENCE: 0.50\n"
                "ALLOC_CNY: 0\nDOMINANT_VIEW: algorithm\n"
                "NOTE: 本地确定性算法直出，本轮未调用LLM委员会。"
            ),
            market_data=market_data,
            portfolio_summary=portfolio_summary,
            prior_insights="",
        )
        cio_memo = report.cio_memo or ""
        parsed: Dict[str, Any] = {"verdict": "HOLD", "confidence": 0.50, "alloc_cny": 0, "dominant_view": "algorithm"}
    else:
        from core.committee import parse_cio_memo, run_committee
        res = run_committee(
            asset=asset,
            market_data=market_data,
            macro_view=macro_view,
            portfolio_summary=portfolio_summary,
            prior_insights="",
            regime_brief=regime_brief,
            wealth_context_view=wealth_context,
            current_price=current_price or None,
            persist_to_memory=False,
            max_debate_rounds=max_debate_rounds,
        )
        report = res.get("report")
        if report is None:
            return {
                "success": False,
                "symbol": symbol,
                "name": name,
                "market": market,
                "error": f"委员会返回空 report: {res.get('error', 'unknown')}",
                "elapsed_sec": round((datetime.now() - t0).total_seconds(), 1),
            }
        cio_memo = report.cio_memo or ""
        parsed = parse_cio_memo(cio_memo, current_price=current_price)

    atr_pct = metrics.get("atr_pct") if metrics else None
    if atr_pct and current_price > 0:
        atr_amount = current_price * atr_pct / 100
        cio_memo += (
            f"\n[ATR] ATR={atr_amount:.2f}({atr_pct:.1f}%) "
            f"止损2N={current_price - 2 * atr_amount:.2f} 止盈3N={current_price + 3 * atr_amount:.2f}"
        )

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
            regime_probability = get_regime_probability(symbol, regime_label, table=prob_table)
            conditional_return_stats = get_conditional_return_stats(symbol, regime_label)
    except Exception as exc:
        log.warning("regime 概率表不可用: %s", exc)

    from core.buy_signal_miner import mine_historical_buy_signals
    from core.decision_optimizer import optimize_committee_decision
    from core.decision_synthesis import synthesize_decision
    from core.entry_exit_points import compute_entry_exit_points
    from core.right_side_trend_gate import evaluate_right_side_trend_gate
    from core.transaction_cost_portfolio import portfolio_decision_as_optimizer

    use_portfolio = bool(portfolio_decision and portfolio_decision.get("model"))
    if use_portfolio:
        opt = portfolio_decision_as_optimizer(
            portfolio_decision, price=current_price or 0.0, factor=behavioral_assessment
        )
    else:
        opt = optimize_committee_decision(
            parsed=parsed,
            metrics=metrics,
            symbol=symbol,
            regime_brief=regime_brief,
            current_price=current_price,
            total_assets=total_assets,
            available_cash=cash,
            position_pct=position_pct,
            min_lot_size=min_lot_size,
            bl_anchor_target_pct=target_position_pct,
            market=market,
            risk_preference="moderate",
            regime_probability=regime_probability,
            conditional_return_stats=conditional_return_stats,
            fundamental_assessment=fundamental_assessment,
            position_exit_policy=None,
            behavioral_assessment=behavioral_assessment,
            hk_spatio_assessment=hk_spatio_assessment,
            require_a_share_behavioral=True,
            require_hk_spatio=True,
        )

    entry_exit_plan = compute_entry_exit_points(
        symbol=symbol,
        current_price=current_price,
        metrics=metrics,
        regime_brief=regime_brief,
        market=market,
        conditional_return_stats=conditional_return_stats,
        expected_return_pct=opt.expected_return_pct,
    )
    right_side_gate = evaluate_right_side_trend_gate(
        metrics=metrics,
        regime_brief=regime_brief,
        optimizer_expected_return_pct=opt.expected_return_pct,
        entry_exit_points=entry_exit_plan.as_dict(),
        conditional_return_stats=conditional_return_stats,
        quant_view=report.quant_view or "",
        risk_view=report.risk_view or "",
        cio_memo=cio_memo,
        market=market,
        is_holding=position_pct > 0,
    )

    opt_audit_text = (
        "\n[PORTFOLIO_OPTIMIZER]\n" + json.dumps(portfolio_decision, ensure_ascii=False)
        if use_portfolio
        else opt.audit_text()
    )
    entry_exit_audit_text = entry_exit_plan.audit_text()
    right_side_gate_text = right_side_gate.audit_text()

    optimizer_review = ""
    if not algorithm_only:
        try:
            from core.committee import run_optimizer_review_view
            optimizer_review = run_optimizer_review_view(
                asset=asset,
                optimizer_audit=opt_audit_text,
                entry_exit_audit=entry_exit_audit_text,
                right_side_gate_audit=right_side_gate_text,
                position_exit_policy_audit="",
                regime_brief=regime_brief,
                fundamental_brief=fundamental_brief,
            )
        except Exception as exc:
            optimizer_review = f"[WORKER_UNAVAILABLE] reason=optimizer_review_failed exc_type={type(exc).__name__}"

    has_loss = position_pct > 0 and cost > 0 and current_price > 0 and current_price < cost
    if (not algorithm_only) and not use_portfolio and has_loss and opt.verdict in ("SELL", "TRIM"):
        cio_memo += (
            f"\n[FLOATING_LOSS_PROTECT] 持仓浮亏({(current_price / cost - 1) * 100:.1f}%)，"
            f"优化器{opt.verdict}→保留LLM裁决，需人工判断"
        )
        parsed["alloc_cny"] = 0
        parsed["target_position_pct"] = max(5.0, min(position_pct, 35.0))
    else:
        right_side_blocked = position_pct <= 0 and opt.verdict in {"BUY", "ACCUMULATE"} and not right_side_gate.allow
        if right_side_blocked:
            cio_memo += f"\n[RIGHT_SIDE_GATE_BLOCK] {opt.verdict} -> HOLD reason={right_side_gate.reason}"
            parsed["verdict"] = "HOLD"
            parsed["confidence"] = min(opt.confidence, 0.55)
            parsed["alloc_cny"] = 0
        else:
            parsed["verdict"] = opt.verdict
            parsed["confidence"] = opt.confidence
            parsed["alloc_cny"] = opt.alloc_cny

    cio_memo += opt_audit_text + entry_exit_audit_text + right_side_gate_text
    if optimizer_review:
        cio_memo += f"\n\n[OPTIMIZER_LLM_REVIEW]\n{optimizer_review}"

    buy_signal_backtest = mine_historical_buy_signals(symbol, df_2y)
    decision_synthesis = synthesize_decision(
        symbol=symbol,
        name=name,
        optimizer=opt,
        parsed=parsed,
        entry_exit_points=entry_exit_plan.as_dict(),
        right_side_gate=right_side_gate.as_dict(),
        position_exit_policy={},
        optimizer_review=optimizer_review,
        current_price=current_price,
        is_holding=(position_pct > 0),
        portfolio_optimizer=portfolio_decision,
    )
    cio_memo += decision_synthesis.audit_text()

    from utils.phone_committee import build_mobile_recommendation_text
    formatted_text = build_mobile_recommendation_text(
        symbol=symbol,
        name=name,
        market=market,
        current_price=current_price,
        change_pct=change_pct,
        verdict=parsed.get("verdict", "HOLD"),
        confidence=float(parsed.get("confidence", 0.0)),
        suggested_alloc_cny=float(parsed.get("alloc_cny", 0.0)),
        is_holding=(position_pct > 0),
        entry_exit_points=entry_exit_plan.as_dict(),
        position_exit_policy={},
        right_side_trend_gate=right_side_gate.as_dict(),
        fundamental_score=float(fundamental_assessment.score),
        regime_brief=regime_brief,
        cio_memo=cio_memo,
        is_from_cache=False,
        decision_synthesis=decision_synthesis.as_dict(),
        buy_signal_backtest=buy_signal_backtest.as_dict(),
        behavioral_factor=behavioral_assessment.as_dict() if behavioral_assessment is not None else {},
        hk_spatio_factor=hk_spatio_assessment.as_dict() if hk_spatio_assessment is not None else {},
        decision_mode=resolved_decision_mode,
    )

    gate_context = {
        "metrics": dict(metrics or {}),
        "regime_brief": regime_brief,
        "entry_exit_points": entry_exit_plan.as_dict(),
        "conditional_return_stats": (
            vars(conditional_return_stats).copy()
            if conditional_return_stats is not None and hasattr(conditional_return_stats, "__dict__")
            else conditional_return_stats
        ),
        "quant_view": report.quant_view or "",
        "risk_view": report.risk_view or "",
        "cio_memo": cio_memo,
    }

    elapsed = round((datetime.now() - t0).total_seconds(), 1)
    return {
        "success": True,
        "symbol": symbol,
        "name": name,
        "market": market,
        "sector": sector,
        "industry": industry,
        "verdict": parsed.get("verdict", "HOLD"),
        "confidence": float(parsed.get("confidence", 0.0)),
        "dominant_view": parsed.get("dominant_view", "algorithm"),
        "suggested_alloc_cny": float(parsed.get("alloc_cny", 0.0)),
        "cio_memo": cio_memo,
        "formatted_recommendation": formatted_text,
        "macro_view": report.macro_view or "",
        "quant_view": report.quant_view or "",
        "risk_view": report.risk_view or "",
        "market_data": market_data[:2000],
        "regime": regime_brief[:500],
        "fundamental_model": fundamental_assessment.model_key,
        "fundamental_score": float(fundamental_assessment.score),
        "fundamental_coverage": float(fundamental_assessment.coverage),
        "fundamental_anchor_multiplier": float(fundamental_assessment.anchor_multiplier),
        "entry_exit_points": entry_exit_plan.as_dict(),
        "position_exit_policy": {},
        "right_side_trend_gate": right_side_gate.as_dict(),
        "gate_context": gate_context,
        "optimizer_review": optimizer_review,
        "decision_mode": resolved_decision_mode,
        "decision_synthesis": decision_synthesis.as_dict(),
        "buy_signal_backtest": buy_signal_backtest.as_dict(),
        "behavioral_factor": behavioral_assessment.as_dict() if behavioral_assessment is not None else {},
        "hk_spatio_factor": hk_spatio_assessment.as_dict() if hk_spatio_assessment is not None else {},
        "portfolio_optimizer": portfolio_decision or {},
        "price_info": price_info,
        "elapsed_sec": elapsed,
    }


def _imported_plan_between_weeks(state_file, model, mode, now):
    """Keep the desktop close visible until the next trading week opens."""
    from services.ashare_allocation import _clock

    if not state_file.exists():
        return None
    state = json.loads(state_file.read_text(encoding="utf-8"))
    revision = state.get("desktop_import_revision")
    if not revision or state.get("model") != model:
        return None
    plan = state.get("accounts", {}).get("real") or {}
    if (plan.get("revision") != revision or plan.get("model") != model
            or plan.get("account") != "real" or plan.get("trading_mode") != mode):
        return None
    completed, session, market_open = _clock(now)
    week = tuple(plan.get("week", []))
    if (not market_open and week == datetime.fromisoformat(completed).isocalendar()[:2]
            and week != datetime.fromisoformat(session).isocalendar()[:2]
            and now < datetime.fromisoformat(session + "T09:30:00+08:00")):
        # plan_decision still blocks the previous week's orders as expired.
        return plan
    return None


def _prepare_portfolio_decisions(
    *,
    ledger: Any,
    all_stocks: List[Dict[str, Any]],
    prices: Dict[str, Dict[str, Any]],
    behavioral_factors: Dict[str, Dict[str, Any]],
    trading_mode: str,
    cfg: Dict[str, Any],
    histories_cache: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Dict[str, Any]], Optional[Dict[str, Any]], str]:
    from services.ashare_allocation import (
        active_model_key,
        enabled as portfolio_enabled,
        is_ashare,
        prepare_account_plan,
        plan_decision,
    )

    if not portfolio_enabled(cfg):
        return {}, None, ""
    primary_model = active_model_key(cfg)
    out: Dict[str, Dict[str, Any]] = {}
    state_file = _allocation_state_path()
    real_plan: Optional[Dict[str, Any]] = None
    history_loader = None
    if histories_cache:
        def _cached_loader(sym: str) -> Any:
            key = str(sym).strip().upper()
            cached = histories_cache.get(key)
            if cached is not None and not getattr(cached, "empty", True):
                return cached
            from utils.market_data_provider import get_history_data
            return get_history_data(key, "2y")
        history_loader = _cached_loader

    try:
        summary = ledger.account_summary("real")
        account_holdings = ledger.list_holdings("real")
        trades = ledger.list_trades("real", limit=100000)
        if _is_paired_mirror(ledger):
            # Phase 2B: When paired, Route B weekly plan is strictly read-only from desktop mirror
            real_plan = None
            if state_file.exists():
                try:
                    raw_alloc = json.loads(state_file.read_text(encoding="utf-8"))
                    if isinstance(raw_alloc, dict):
                        cand = (raw_alloc.get("accounts") or {}).get("real")
                        if isinstance(cand, dict) and cand:
                            real_plan = cand
                except Exception as exc:
                    log.warning("读取桌面镜像周计划失败: %s", exc)
            if real_plan is not None:
                for s in all_stocks:
                    if is_ashare(s):
                        sym = str(s["symbol"]).upper()
                        out[sym] = plan_decision(
                            real_plan,
                            symbol=sym,
                            price_info=prices.get(sym) or {},
                            holdings=account_holdings,
                            trades=trades,
                            cash=summary.get("cash_cny", 0.0),
                            require_market_open=True,
                        )
            return out, real_plan, ""
        imported = _imported_plan_between_weeks(
            state_file, primary_model, trading_mode, datetime.now(_SHANGHAI_TZ)
        )
        real_plan = imported or prepare_account_plan(
            account="real",
            holdings=account_holdings,
            trades=trades,
            cash=summary.get("cash_cny", 0.0),
            pending_cash=summary.get("t2_pending_cash_cny", 0.0),
            prices=prices,
            factors=behavioral_factors,
            trading_mode=trading_mode,
            state_path=state_file,
            history_loader=history_loader,
            model_key=primary_model,
        )
        for s in all_stocks:
            if is_ashare(s):
                sym = str(s["symbol"]).upper()
                # The desktop preview looks for jobs/market_monitor_config.json.
                # Android uses the plan and ledger snapshot from this local round.
                out[sym] = plan_decision(
                    real_plan,
                    symbol=sym,
                    price_info=prices.get(sym) or {},
                    holdings=account_holdings,
                    trades=trades,
                    cash=summary.get("cash_cny", 0.0),
                    require_market_open=bool(imported),
                )
        return out, real_plan, ""
    except Exception as exc:
        log.warning("A股组合计划暂停: %s", exc)
        return out, None, str(exc)


def _build_behavioral_factor_context_paired(
    stocks: List[Dict[str, Any]],
    *,
    model_key: str,
    histories_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Read-only Route B primary factor context from desktop mirror (never writes state file)."""
    state_file = _behavioral_state_path()
    if not state_file.exists():
        return {}
    try:
        active = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("桌面镜像主行为因子文件不可读，跳过计算: %s", exc)
        return {}
    if not isinstance(active, dict) or not active:
        return {}
    if active.get("model") and active.get("model") != model_key:
        log.warning(
            "桌面镜像主行为因子模型不匹配 (%s != %s)；跳过本轮因子映射",
            active.get("model"),
            model_key,
        )
        return {}
    targets = active.get("targets") or {}
    revision = str(active.get("targets_effective_at") or active.get("rebalance_date") or "")
    if not isinstance(targets, dict) or not targets or not revision:
        return {}

    from core.ashare_behavioral_factor import assess_behavioral_universe
    from jobs.market_monitor_quotes import apply_frozen_membership
    from utils.market_data_provider import get_history_data

    symbols = sorted({
        str(stock.get("symbol") or "").strip().upper()
        for stock in stocks
        if str(stock.get("market") or "a").lower() == "a"
        and len(str(stock.get("symbol") or "").strip()) == 6
    })
    histories: Dict[str, Any] = {}
    for symbol in symbols:
        cached = histories_cache.get(symbol) if histories_cache is not None else None
        if cached is not None and not getattr(cached, "empty", True):
            histories[symbol] = cached
        else:
            try:
                frame = get_history_data(symbol, "2y")
                if frame is not None and not getattr(frame, "empty", True):
                    histories[symbol] = frame
                    if histories_cache is not None:
                        histories_cache[symbol] = frame
            except Exception as exc:
                log.warning("配对模式行为因子历史数据缺失 %s: %s", symbol, exc)
    assessments = assess_behavioral_universe(histories, model_key=model_key) if histories else {}
    return apply_frozen_membership(assessments, targets, revision, ";desktop_mirror_readonly")


def run_full_analysis_local() -> str:
    """Run full desktop-equivalent monitor round locally (Route B + Shadow P7 + guards + snapshot)."""
    _require_init()
    from core.hk_spatio_temporal_factor import normalize_hk_symbol
    from jobs.market_monitor_alerts import select_optimal_actionable_alerts
    from jobs.market_monitor_entry_exit import load_entry_exit_alert_state, update_entry_exit_alert_state
    from jobs.market_monitor_guards import apply_limit_up_guard, apply_repeated_trade_guard
    from jobs.market_monitor_quotes import build_behavioral_factor_context, build_hk_spatio_factor_context
    from jobs.market_monitor_runtime import build_holdings_list
    from jobs.market_monitor_snapshot import build_monitor_window_snapshot
    from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode
    from services.ashare_allocation import (
        active_factor_model_key,
        active_model_key,
        enabled as portfolio_enabled,
        shadow_model_key,
    )
    from utils.market_data_provider import fetch_prices
    from utils.safe_persistence import atomic_write_json

    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        synced_cfg, holdings, watchlist, cash, t2_pending, fallback_total = _load_real_stocks_and_summary(ledger, cfg)
        all_stocks = holdings + watchlist
        all_symbols = [str(s["symbol"]).upper() for s in all_stocks if s.get("symbol")]
        trading_mode = normalize_trading_mode(synced_cfg.get("trading_mode", DEFAULT_TRADING_MODE))
        primary_model = active_model_key(synced_cfg)
        factor_model = active_factor_model_key(synced_cfg)
        shadow_model = shadow_model_key(synced_cfg)
        use_portfolio = portfolio_enabled(synced_cfg)

        prices_raw = fetch_prices(all_symbols) if all_symbols else {}
        prices = {str(k).upper(): v for k, v in prices_raw.items()}
        total_assets = _compute_live_total_assets(holdings, cash, t2_pending, prices, fallback_total)

        for s in all_stocks:
            sym = str(s.get("symbol") or "").upper()
            units = _safe_num(s.get("units"))
            px = _safe_num((prices.get(sym) or {}).get("price"), _safe_num(s.get("cost")))
            if units > 0 and px > 0 and total_assets > 0:
                s["position_pct"] = round(units * px / total_assets * 100.0, 4)

        round_histories: Dict[str, Any] = {}
        paired_mirror = _is_paired_mirror(ledger)
        try:
            if paired_mirror:
                behavioral_factors = _build_behavioral_factor_context_paired(
                    all_stocks,
                    model_key=factor_model,
                    histories_cache=round_histories,
                )
            else:
                behavioral_factors = build_behavioral_factor_context(
                    all_stocks,
                    state_path=_behavioral_state_path(),
                    model_key=factor_model,
                    histories_cache=round_histories,
                )
        except Exception as exc:
            log.warning("A股行为因子横截面不可用: %s", exc)
            behavioral_factors = {}

        try:
            hk_spatio_factors = build_hk_spatio_factor_context(all_stocks, state_path=_hk_spatio_state_path())
        except Exception as exc:
            log.warning("港股时空动量横截面不可用: %s", exc)
            hk_spatio_factors = {}

        portfolio_decisions, real_plan, portfolio_err = _prepare_portfolio_decisions(
            ledger=ledger,
            all_stocks=all_stocks,
            prices=prices,
            behavioral_factors=behavioral_factors,
            trading_mode=trading_mode,
            cfg=synced_cfg,
            histories_cache=round_histories,
        )

        entry_exit_state_before = load_entry_exit_alert_state(_alert_state_path())
        results: List[Dict[str, Any]] = []
        results_by_sym: Dict[str, Dict[str, Any]] = _read_committee_results_cache()
        today_iso = datetime.now(_SHANGHAI_TZ).date().isoformat()

        for stock in all_stocks:
            sym = str(stock.get("symbol") or "").upper()
            price_info = prices.get(sym) or {}
            if not price_info or _safe_num(price_info.get("price")) <= 0:
                results.append({"success": False, "symbol": sym, "name": stock.get("name", sym), "error": "行情缺失"})
                continue

            other_holdings = build_holdings_list(holdings, sym)
            res = _analyze_symbol_local(
                stock=stock,
                all_holdings=other_holdings,
                price_info=price_info,
                total_assets=total_assets,
                cash=cash,
                t2_pending=t2_pending,
                behavioral_factor=behavioral_factors.get(sym),
                hk_spatio_factor=hk_spatio_factors.get(normalize_hk_symbol(sym)),
                portfolio_decision=portfolio_decisions.get(sym),
                max_debate_rounds=2,
            )
            if res.get("success"):
                analysis_id = ledger.new_analysis_id(sym, "phone")
                res["analysis_id"] = analysis_id
                res = apply_repeated_trade_guard(
                    res,
                    stock=stock,
                    current_price=_safe_num(price_info.get("price")),
                    ledger=ledger,
                    entry_exit_state=entry_exit_state_before,
                    account="real",
                )
                res = apply_limit_up_guard(res, price_info=price_info)
                try:
                    ledger.record_decision(res, account="real", analysis_id=analysis_id, trade_date=today_iso)
                except Exception as exc:
                    log.warning("真实账户决策记录失败 %s: %s", sym, exc)
                results_by_sym[sym] = res
            results.append(res)

        real_trades_now = ledger.list_trades("real", limit=100000)
        same_day_bought: Dict[str, float] = {}
        for tr in real_trades_now:
            if str(tr.get("trade_date") or "")[:10] == today_iso and str(tr.get("direction") or "").upper() == "BUY":
                tr_sym = str(tr.get("symbol") or "").upper()
                same_day_bought[tr_sym] = same_day_bought.get(tr_sym, 0.0) + _safe_num(tr.get("units"))

        actionable, suppressed_alerts = select_optimal_actionable_alerts(
            results=results,
            prices=prices,
            cash=cash,
            stocks=all_stocks,
            entry_exit_state=entry_exit_state_before,
            max_alerts=int(synced_cfg.get("max_action_alerts", 4) or 4),
            portfolio_value=total_assets,
            max_single_position_pct=float(synced_cfg.get("max_single_position_pct", 25.0) or 25.0),
            max_sector_position_pct=float(synced_cfg.get("max_sector_position_pct", 35.0) or 35.0),
            trading_mode=trading_mode,
            same_day_bought_units_by_symbol=same_day_bought,
        )

        # Synchronize isolated Shadow P7 tracker alongside desktop production logic
        shadow_alert_msg: Optional[str] = None
        now_local = datetime.now(_SHANGHAI_TZ)
        if not _is_paired_mirror(ledger):
            try:
                from services.shadow_p7_tracker import (
                    invalidate_shadow_tracker_if_model_changed,
                    load_shadow_holding_symbols,
                    run_shadow_p7_round,
                )

                invalidate_shadow_tracker_if_model_changed(
                    primary_model=primary_model if use_portfolio else "__portfolio_disabled__",
                    shadow_model=shadow_model,
                    tracker_path=_shadow_p7_tracker_path(),
                    now=now_local,
                )
                if use_portfolio and shadow_model and primary_model != shadow_model and not (real_plan is None and not portfolio_err):
                    real_summary_now = ledger.account_summary("real")
                    real_holdings_now = ledger.list_holdings("real")
                    shadow_prices = dict(prices)
                    shadow_held_syms = load_shadow_holding_symbols(_shadow_p7_tracker_path())
                    missing_shadow = [
                        s for s in shadow_held_syms
                        if s not in shadow_prices or _safe_num((shadow_prices.get(s) or {}).get("price")) <= 0
                    ]
                    if missing_shadow:
                        try:
                            fetched_shadow = fetch_prices(missing_shadow)
                            if isinstance(fetched_shadow, dict):
                                shadow_prices.update({str(k).upper(): v for k, v in fetched_shadow.items()})
                        except Exception as exc:
                            log.warning("补充影子P7独有持仓报价失败 %s: %s", missing_shadow, exc)

                    entry_gates_ = {
                        str(r["symbol"]).upper(): r.get("right_side_trend_gate")
                        for r in results
                        if r and r.get("success") and r.get("right_side_trend_gate")
                    }
                    gate_contexts_ = {
                        str(r["symbol"]).upper(): r.get("gate_context")
                        for r in results
                        if r and r.get("success") and isinstance(r.get("gate_context"), dict) and r.get("gate_context")
                    }
                    captured_alerts: List[str] = []

                    def _android_shadow_notify(title: str, body: str) -> None:
                        captured_alerts.append(f"{title}: {body}")

                    run_shadow_p7_round(
                        config=synced_cfg,
                        prices=shadow_prices,
                        all_stocks=all_stocks,
                        real_holdings=real_holdings_now,
                        real_cash=float(real_summary_now.get("cash_cny", cash) or 0.0),
                        real_pending_cash=float(real_summary_now.get("t2_pending_cash_cny", t2_pending) or 0.0),
                        real_trades=real_trades_now,
                        real_actionable=actionable,
                        real_plan=real_plan,
                        now=now_local,
                        tracker_path=_shadow_p7_tracker_path(),
                        alloc_state_path=_shadow_p7_alloc_state_path(),
                        factor_state_path=_shadow_p7_factor_state_path(),
                        report_md_path=_shadow_p7_report_md_path(),
                        report_json_path=_shadow_p7_report_json_path(),
                        notify_fn=_android_shadow_notify,
                        prefetched_histories=round_histories or None,
                        entry_gates_by_symbol=entry_gates_,
                        gate_contexts_by_symbol=gate_contexts_ or None,
                    )
                    if captured_alerts:
                        shadow_alert_msg = captured_alerts[-1]
            except Exception as exc:
                log.warning("影子P7对照轮次跳过: %s: %s", type(exc).__name__, exc)

        holding_symbols = {
            str(h.get("symbol") or "").upper()
            for h in holdings
            if _safe_num(h.get("units")) > 0 or _safe_num(h.get("position_pct")) > 0
        }
        entry_exit_alerts, entry_exit_watch = update_entry_exit_alert_state(
            results=results,
            prices=prices,
            holding_symbols=holding_symbols,
            stocks=all_stocks,
            state_path=_alert_state_path(),
        )

        now_time = now_local.strftime("%H:%M")
        snapshot = build_monitor_window_snapshot(
            round_time=now_time,
            results=results,
            actionable=actionable,
            prices=prices,
            stocks=all_stocks,
            entry_exit_watch=entry_exit_watch,
            entry_exit_alerts=entry_exit_alerts,
            suppressed_alerts=suppressed_alerts,
            cash=cash,
            total_assets=total_assets,
            t2_pending_cash=t2_pending,
            trading_mode=trading_mode,
            monitor_action_email_enabled=False,
        )
        snapshot["allocation_model"] = primary_model
        snapshot["shadow_model"] = shadow_model
        atomic_write_json(_snapshot_path(), snapshot)
        _save_committee_results_cache(results_by_sym)

        resp_payload: Dict[str, Any] = {
            "success": True,
            "snapshot": snapshot,
            "confirmed_alerts": entry_exit_alerts,
        }
        if shadow_alert_msg:
            resp_payload["shadow_alert"] = shadow_alert_msg
        return json.dumps(resp_payload, ensure_ascii=False)
    except Exception as exc:
        log.exception("run_full_analysis_local failed: %s", exc)
        return json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
    finally:
        ledger.close()


def run_single_analysis_local(
    symbol: str,
    name: str = "",
    market: str = "a",
    sector: str = "",
    industry: str = "",
) -> str:
    """Analyze a single stock (holding, watchlist, or searched symbol) locally."""
    _require_init()
    from core.hk_spatio_temporal_factor import normalize_hk_symbol
    from jobs.market_monitor_entry_exit import load_entry_exit_alert_state
    from jobs.market_monitor_guards import apply_limit_up_guard, apply_repeated_trade_guard
    from jobs.market_monitor_quotes import build_behavioral_factor_context, build_hk_spatio_factor_context
    from jobs.market_monitor_runtime import build_holdings_list
    from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode
    from services.ashare_allocation import active_factor_model_key
    from utils.market_data_provider import fetch_prices

    norm_sym, norm_mkt = _normalize_symbol_market(symbol, market)
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        synced_cfg, holdings, watchlist, cash, t2_pending, fallback_total = _load_real_stocks_and_summary(ledger, cfg)
        all_stocks = holdings + watchlist
        stock = next((s for s in all_stocks if str(s.get("symbol") or "").upper() == norm_sym), None)
        if stock is None:
            stock = {
                "symbol": norm_sym,
                "name": name or norm_sym,
                "market": norm_mkt,
                "sector": sector,
                "industry": industry or sector,
                "position_pct": 0.0,
                "cost": 0.0,
                "units": 0.0,
                "min_lot_size": 200 if norm_sym.startswith(("688", "689")) else 100,
            }
            factor_universe = [*all_stocks, stock]
        else:
            factor_universe = all_stocks

        batch_syms = list({norm_sym, *[str(s.get("symbol") or "").upper() for s in factor_universe if s.get("symbol")]})
        prices_raw = fetch_prices(batch_syms)
        prices = {str(k).upper(): v for k, v in prices_raw.items()}
        price_info = prices.get(norm_sym) or {"price": 0.0, "prev_close": 0.0, "change_pct": 0.0, "name": name or norm_sym}
        total_assets = _compute_live_total_assets(holdings, cash, t2_pending, prices, fallback_total)

        behavioral_factors: Dict[str, Dict[str, Any]] = {}
        behavioral_factor = None
        hk_spatio_factor = None
        round_histories: Dict[str, Any] = {}
        factor_model = active_factor_model_key(synced_cfg)
        if norm_mkt == "a":
            try:
                if _is_paired_mirror(ledger):
                    behavioral_factors = _build_behavioral_factor_context_paired(
                        factor_universe,
                        model_key=factor_model,
                        histories_cache=round_histories,
                    )
                else:
                    behavioral_factors = build_behavioral_factor_context(
                        factor_universe,
                        state_path=_behavioral_state_path(),
                        model_key=factor_model,
                        histories_cache=round_histories,
                    )
                behavioral_factor = behavioral_factors.get(norm_sym)
            except Exception as exc:
                log.warning("单标的行为因子计算失败: %s", exc)
        elif norm_mkt == "hk":
            try:
                hk_spatio_factor = build_hk_spatio_factor_context(
                    factor_universe, state_path=_hk_spatio_state_path()
                ).get(normalize_hk_symbol(norm_sym))
            except Exception as exc:
                log.warning("单标的港股因子计算失败: %s", exc)

        trading_mode = normalize_trading_mode(synced_cfg.get("trading_mode", DEFAULT_TRADING_MODE))
        portfolio_decision = None
        if norm_mkt == "a" and any(str(s.get("symbol") or "").upper() == norm_sym for s in all_stocks):
            all_p, _, _ = _prepare_portfolio_decisions(
                ledger=ledger,
                all_stocks=all_stocks,
                prices=prices,
                behavioral_factors=behavioral_factors,
                trading_mode=trading_mode,
                cfg=synced_cfg,
                histories_cache=round_histories,
            )
            portfolio_decision = all_p.get(norm_sym)

        other_holdings = build_holdings_list(holdings, norm_sym)
        res = _analyze_symbol_local(
            stock=stock,
            all_holdings=other_holdings,
            price_info=price_info,
            total_assets=total_assets,
            cash=cash,
            t2_pending=t2_pending,
            behavioral_factor=behavioral_factor,
            hk_spatio_factor=hk_spatio_factor,
            portfolio_decision=portfolio_decision,
            max_debate_rounds=4,
        )
        if res.get("success"):
            entry_exit_state = load_entry_exit_alert_state(_alert_state_path())
            res = apply_repeated_trade_guard(
                res,
                stock=stock,
                current_price=_safe_num(price_info.get("price")),
                ledger=ledger,
                entry_exit_state=entry_exit_state,
                account="real",
            )
            res = apply_limit_up_guard(res, price_info=price_info)
            analysis_id = ledger.new_analysis_id(norm_sym, "phone_single")
            res["analysis_id"] = analysis_id
            try:
                ledger.record_decision(res, account="real", analysis_id=analysis_id)
            except Exception as exc:
                log.warning("记录单标的决策失败: %s", exc)

            cached = _read_committee_results_cache()
            cached[norm_sym] = res
            _save_committee_results_cache(cached)

        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        log.exception("run_single_analysis_local failed: %s", exc)
        return json.dumps({"success": False, "symbol": norm_sym, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
    finally:
        ledger.close()


def _fetch_eastmoney_sector_flows_direct(*, max_sectors: int = 8, max_leaders: int = 5) -> List[Dict[str, Any]]:
    """Fetch top A-share industry sector fund flows & leaders directly from Eastmoney JSON API."""
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
    try:
        resp = requests.get(
            "https://push2.eastmoney.com/api/qt/clist/get",
            params={
                "pn": 1,
                "pz": max_sectors,
                "po": 1,
                "np": 1,
                "fltt": 2,
                "invt": 2,
                "fid": "f62",
                "fs": "m:90+t:2+f:!50",
                "fields": "f12,f14,f2,f3,f62,f184,f204,f205",
            },
            headers=headers,
            timeout=12,
        )
        resp.raise_for_status()
        diff = ((resp.json() or {}).get("data") or {}).get("diff") or []
    except Exception as exc:
        log.warning("Eastmoney sector fund flow fetch failed: %s", exc)
        return []

    rows: List[Dict[str, Any]] = []
    for index, item in enumerate(diff[:max_sectors], start=1):
        board_code = str(item.get("f12") or "").strip()
        sector_name = str(item.get("f14") or "").strip()
        if not board_code or not sector_name:
            continue
        leaders: List[Dict[str, Any]] = []
        leader_code = str(item.get("f205") or "").strip()
        leader_name = str(item.get("f204") or "").strip()
        if leader_code.isdigit() and len(leader_code) == 6:
            leaders.append({
                "symbol": leader_code,
                "name": leader_name or leader_code,
                "reason": f"{sector_name}板块领涨/主力资金关注",
                "main_net_inflow_cny": _safe_num(item.get("f62")),
                "change_pct": _safe_num(item.get("f3")),
            })
        rows.append({
            "rank": index,
            "board_code": board_code,
            "sector": sector_name,
            "change_pct": _safe_num(item.get("f3")),
            "main_net_inflow_cny": _safe_num(item.get("f62")),
            "fund_flow_source": "eastmoney_direct",
            "leaders": leaders,
        })

    # Fetch top constituents by main net inflow per board in parallel
    def _fetch_board_leaders(board_code: str, sector_name: str) -> List[Dict[str, Any]]:
        try:
            r = requests.get(
                "https://push2.eastmoney.com/api/qt/clist/get",
                params={
                    "pn": 1,
                    "pz": max_leaders,
                    "po": 1,
                    "np": 1,
                    "fltt": 2,
                    "invt": 2,
                    "fid": "f62",
                    "fs": f"b:{board_code}+f:!50",
                    "fields": "f12,f14,f2,f3,f62",
                },
                headers=headers,
                timeout=10,
            )
            r.raise_for_status()
            stocks = ((r.json() or {}).get("data") or {}).get("diff") or []
            out: List[Dict[str, Any]] = []
            for rank_i, st in enumerate(stocks[:max_leaders], start=1):
                code = str(st.get("f12") or "").strip()
                if code.isdigit() and len(code) == 6 and code[0] in {"0", "2", "3", "4", "6", "8"}:
                    out.append({
                        "symbol": code,
                        "name": str(st.get("f14") or code),
                        "reason": f"{sector_name}板块内资金流排名第 {rank_i}",
                        "main_net_inflow_cny": _safe_num(st.get("f62")),
                        "change_pct": _safe_num(st.get("f3")),
                    })
            return out
        except Exception:
            return []

    if rows:
        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
            futs = {pool.submit(_fetch_board_leaders, row["board_code"], row["sector"]): row for row in rows}
            for fut in as_completed(futs):
                row = futs[fut]
                try:
                    fetched = fut.result()
                    if fetched:
                        row["leaders"] = fetched
                except Exception:
                    pass
    return rows


def run_daily_selection_local(max_news: int = 25, max_stocks: int = 12) -> str:
    """Execute deterministic A-share daily stock selection locally without server or akshare."""
    _require_init()
    from core.daily_stock_selector import build_daily_selection, result_to_dict
    from services.news_sources import RawNewsItem, fetch_all
    from services.news_sources.domestic_hot_news import enrich_news_items, extract_stock_symbols_from_text
    from utils.akshare_data import get_history_data
    from utils.fundamental_data import get_fundamental_snapshot
    from core.fundamental_model import assess_fundamentals
    from utils.safe_persistence import atomic_write_json

    try:
        items = fetch_all(
            queries=None,
            domestic=True,
            max_per_source=max_news,
            extract_fulltext=False,
            timeout_sec=25,
        )
        enriched = enrich_news_items(items)
        for idx, item in enumerate(enriched):
            text = f"{item.title} {item.snippet} {item.text}"
            extracted = extract_stock_symbols_from_text(text)
            if extracted:
                meta = dict(item.raw_meta or {})
                meta["extracted_symbols"] = extracted
                enriched[idx] = RawNewsItem(
                    src_name=item.src_name,
                    title=item.title,
                    url=item.url,
                    snippet=item.snippet,
                    text=item.text,
                    published_at=item.published_at,
                    fetched_at=item.fetched_at,
                    raw_meta=meta,
                )

        sector_flows = _fetch_eastmoney_sector_flows_direct(max_sectors=8, max_leaders=5)
        flow_items: List[RawNewsItem] = []
        for flow in sector_flows:
            sector = flow.get("sector")
            leaders = flow.get("leaders") or []
            if sector and leaders:
                flow_items.append(
                    RawNewsItem(
                        src_name="sector_fund_flow",
                        title=f"{sector}板块主力资金净流入靠前",
                        url="eastmoney://sector_fund_flow",
                        snippet="大资金流向板块信号",
                        raw_meta={
                            "hot_score": max(10_000, abs(_safe_num(flow.get("main_net_inflow_cny"))) / 1000),
                            "sectors": [{"sector": sector, "leaders": leaders}],
                        },
                    )
                )

        combined_items = [*enriched, *flow_items]

        # Collect unique A-share candidate symbols
        candidates: List[tuple[str, str, str]] = []
        seen: set[str] = set()
        for item in combined_items:
            for sector in (item.raw_meta or {}).get("sectors", []) or []:
                sector_name = str(sector.get("sector") or "")
                for leader in sector.get("leaders", []) or []:
                    sym = str(leader.get("symbol") or "").strip()
                    if sym.isdigit() and len(sym) == 6 and sym[0] in {"0", "2", "3", "4", "6", "8"} and sym not in seen:
                        seen.add(sym)
                        candidates.append((sym, str(leader.get("name") or sym), sector_name))
            for ext in (item.raw_meta or {}).get("extracted_symbols", []) or []:
                sym = str(ext.get("symbol") or "").strip()
                if sym.isdigit() and len(sym) == 6 and sym[0] in {"0", "2", "3", "4", "6", "8"} and sym not in seen:
                    seen.add(sym)
                    candidates.append((sym, str(ext.get("name") or sym), ""))

        # Cap candidates so mobile execution completes promptly
        candidates = candidates[:32]
        history: Dict[str, Any] = {}
        fundamentals: Dict[str, Dict[str, Any]] = {}

        def _load_cand(cand: tuple[str, str, str]):
            sym, cname, csector = cand
            df = None
            fund_info = None
            try:
                df = get_history_data(sym, "2y")
            except Exception:
                df = None
            try:
                fsnap = get_fundamental_snapshot(sym, "a")
                fa = assess_fundamentals(
                    symbol=sym, name=cname, sector=csector, market="a", metrics=fsnap.get("metrics") or {}
                )
                fund_info = {
                    "score": fa.score,
                    "model": fa.model_key,
                    "reason": f"基本面 {fa.score:.0f}，覆盖度 {fa.coverage:.0%}",
                }
            except Exception:
                fund_info = None
            return sym, df, fund_info

        if candidates:
            with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
                for sym, df, fund_info in pool.map(_load_cand, candidates):
                    if df is not None and not df.empty:
                        history[sym] = df
                    if fund_info:
                        fundamentals[sym] = fund_info

        cfg = _load_config_dict()
        cash_constraint = _safe_num(cfg.get("cash"), -1.0)
        if cash_constraint < 0:
            cash_constraint = None

        result = build_daily_selection(
            combined_items,
            history,
            max_stocks=max_stocks,
            available_cash_cny=cash_constraint,
            sector_fund_flows=sector_flows,
            fundamentals_by_symbol=fundamentals,
        )
        payload = result_to_dict(result)
        payload["generated_at"] = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
        payload["source_news_count"] = len(enriched)
        payload["sector_fund_flow_count"] = len(sector_flows)
        payload["message"] = f"本地选股完成（{len(payload.get('stocks') or [])}只候选）"

        atomic_write_json(_selection_cache_path(), payload)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        log.exception("run_daily_selection_local failed: %s", exc)
        return json.dumps({"stocks": [], "message": f"本地选股失败: {exc}"}, ensure_ascii=False)


def fetch_news_local(max_per_source: int = 15) -> str:
    """Fetch domestic hot news locally and group into WeekendNewsResponse cards."""
    _require_init()
    from services.news_sources import fetch_all
    from services.news_sources.domestic_hot_news import enrich_news_items, summarize_sector_hits
    from utils.safe_persistence import atomic_write_json

    try:
        items = fetch_all(
            queries=None,
            domestic=True,
            max_per_source=max_per_source,
            extract_fulltext=False,
            timeout_sec=20,
        )
        enriched = enrich_news_items(items)
        summary = summarize_sector_hits(enriched)

        cards: List[Dict[str, Any]] = []
        for row in summary:
            sector = str(row.get("sector") or "市场热点")
            hits = int(row.get("hits") or 1)
            titles = [str(t) for t in (row.get("titles") or [])[:3]]
            leaders = [
                {
                    "symbol": str(ld.get("symbol") or ""),
                    "name": str(ld.get("name") or ""),
                    "code": str(ld.get("symbol") or ""),
                    "reason": str(ld.get("reason") or f"{sector}龙头"),
                }
                for ld in (row.get("leaders") or [])
            ]
            cards.append({
                "title": titles[0] if titles else f"{sector}主线聚焦",
                "sector": sector,
                "logic": "；".join(titles) if titles else f"多源快讯聚焦{sector}主题",
                "heat_score": float(min(100, max(50, hits * 15))),
                "freshness_score": 90.0,
                "leaders": leaders,
                "risk_note": "本地快讯自动聚合，注意短线脉冲分化风险。",
            })

        if not cards and enriched:
            for item in enriched[:8]:
                cards.append({
                    "title": item.title,
                    "sector": "综合财经",
                    "logic": item.snippet or item.title,
                    "heat_score": 65.0,
                    "freshness_score": 85.0,
                    "leaders": [],
                    "risk_note": "实时新闻直采，请结合个股趋势确认。",
                })

        payload = {"cards": cards, "source": f"local_domestic_news ({len(enriched)}条)"}
        atomic_write_json(_news_cache_path(), payload)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        log.exception("fetch_news_local failed: %s", exc)
        return json.dumps({"cards": [], "source": f"error: {exc}"}, ensure_ascii=False)


def search_symbol_local(query: str, limit: int = 8) -> str:
    """Search A-share / HK symbol by code or name via Tencent Smartbox HTTP API."""
    q = str(query or "").strip()
    if not q:
        return json.dumps({"success": True, "results": []}, ensure_ascii=False)

    results: List[Dict[str, Any]] = []
    try:
        resp = requests.get(
            f"https://smartbox.gtimg.cn/s3/?v=2&q={quote(q)}&t=all",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        text = resp.text or ""
        if 'v_hint="' in text:
            body = text.split('v_hint="', 1)[1].rsplit('"', 1)[0]
            # Decode unicode escapes like \u8d35\u5dde\u8305\u53f0
            try:
                body = body.encode("utf-8").decode("unicode_escape")
            except Exception:
                pass
            for entry in body.split("^"):
                parts = entry.split("~")
                if len(parts) < 5:
                    continue
                mkt_prefix, code, name, _pinyin, kind = parts[0], parts[1], parts[2], parts[3], parts[4]
                if mkt_prefix in {"sh", "sz", "bj"} and code.isdigit() and len(code) == 6:
                    results.append({"symbol": code, "shortname": name, "market": "a", "kind": kind})
                elif mkt_prefix == "hk" and code.isdigit():
                    results.append({"symbol": code.zfill(5), "shortname": name, "market": "hk", "kind": kind})
                if len(results) >= limit:
                    break
    except Exception as exc:
        log.warning("Tencent smartbox search failed: %s", exc)

    # Fallback: if user typed exact 5 or 6 digit code
    if not results and q.isdigit() and len(q) in {5, 6}:
        mkt = "hk" if len(q) == 5 else "a"
        results.append({"symbol": q, "shortname": q, "market": mkt, "kind": "DIRECT"})

    return json.dumps({"success": True, "results": results}, ensure_ascii=False)


def add_to_watchlist_local(
    symbol: str,
    name: str,
    sector: str = "",
    market: str = "",
    op_id: str = "",
) -> str:
    _require_init()
    norm_sym, norm_mkt = _normalize_symbol_market(symbol, market)
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        mode = _write_mode_or_raise(ledger)
        if mode == "outbox":
            queued = _enqueue_mobile_outbox_op(
                ledger,
                op_type="ADD_WATCHLIST",
                op_id=op_id,
                payload={
                    "symbol": norm_sym,
                    "name": name or norm_sym,
                    "market": norm_mkt,
                    "sector": sector,
                    "industry": sector,
                    "min_lot_size": 200 if norm_sym.startswith("688") else 100,
                },
            )
            return json.dumps(
                {
                    "success": True,
                    "queued": True,
                    "added": True,
                    "op_id": queued["op_id"],
                    "message": f"已加入同步队列，正在同步到桌面自选: {name or norm_sym}",
                },
                ensure_ascii=False,
            )
        ledger.ensure_initialized(cfg)
        added = ledger.add_holding(
            account="real",
            symbol=norm_sym,
            name=name or norm_sym,
            market=norm_mkt,
            sector=sector,
            industry=sector,
            units=0.0,
            cost=0.0,
            min_lot_size=200 if norm_sym.startswith("688") else 100,
        )
        msg = f"已加入关注列表: {name or norm_sym}" if added else "已在持仓或关注列表"
        return json.dumps({"success": True, "message": msg, "added": added}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def delete_from_watchlist_local(symbol: str, op_id: str = "") -> str:
    _require_init()
    norm_sym, _ = _normalize_symbol_market(symbol)
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        mode = _write_mode_or_raise(ledger)
        if mode == "outbox":
            row = ledger.conn.execute(
                "SELECT units FROM holdings WHERE account = 'real' AND UPPER(symbol) = ?",
                (norm_sym,),
            ).fetchone()
            if row is not None and float(row["units"] or 0.0) > 1e-6:
                raise ValueError(f"{norm_sym} 当前持有 {float(row['units']):.0f} 股，不能删除持仓标的")
            queued = _enqueue_mobile_outbox_op(
                ledger,
                op_type="DELETE_WATCHLIST",
                op_id=op_id,
                payload={"symbol": norm_sym},
            )
            return json.dumps(
                {
                    "success": True,
                    "queued": True,
                    "op_id": queued["op_id"],
                    "message": f"已加入同步队列，正在从桌面端删除关注: {norm_sym}",
                },
                ensure_ascii=False,
            )
        ledger.ensure_initialized(cfg)
        deleted = ledger.delete_holding("real", norm_sym)
        if not deleted:
            # Also clean from config directly if not in ledger
            cfg["watchlist"] = [
                w for w in (cfg.get("watchlist") or []) if str(w.get("symbol") or "").upper() != norm_sym
            ]
            _save_config_dict(cfg)
        return json.dumps({"success": True, "message": "已删除关注"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def update_holding_local(symbol: str, units: float, avg_cost: float, is_tracking_only: bool) -> str:
    _require_init()
    norm_sym, norm_mkt = _normalize_symbol_market(symbol)
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        _require_local_write_allowed(ledger)
        ledger.ensure_initialized(cfg)
        ok = ledger.update_holding(
            account="real",
            symbol=norm_sym,
            units=0.0 if is_tracking_only else float(units),
            cost=0.0 if is_tracking_only else float(avg_cost),
            is_tracking_only=bool(is_tracking_only),
        )
        if not ok:
            ledger.add_holding(
                account="real",
                symbol=norm_sym,
                name=norm_sym,
                market=norm_mkt,
                sector="",
                industry="",
                units=0.0 if is_tracking_only else float(units),
                cost=0.0 if is_tracking_only else float(avg_cost),
            )
        return json.dumps({"success": True, "message": "持仓数据更新成功"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def execute_trade_local(
    symbol: str,
    direction: str,
    units: float,
    price: float,
    note: str = "",
    market: str = "",
    op_id: str = "",
) -> str:
    _require_init()
    norm_sym, norm_mkt = _normalize_symbol_market(symbol, market)
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        mode = _write_mode_or_raise(ledger)
        dir_up = str(direction or "").strip().upper()
        units_val = float(units)
        price_val = float(price)
        if dir_up not in {"BUY", "SELL"} or units_val <= 0 or price_val <= 0:
            raise ValueError("交易方向、股数或价格不合法")
        if mode == "outbox":
            today_iso = datetime.now(_SHANGHAI_TZ).strftime("%Y-%m-%d")
            exec_iso = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
            queued = _enqueue_mobile_outbox_op(
                ledger,
                op_type="RECORD_MANUAL_FILL",
                op_id=op_id,
                payload={
                    "symbol": norm_sym,
                    "market": norm_mkt,
                    "direction": dir_up,
                    "units": units_val,
                    "price": price_val,
                    "trade_date": today_iso,
                    "executed_at": exec_iso,
                    "note": note or "android_sync_exec",
                },
            )
            return json.dumps(
                {
                    "success": True,
                    "queued": True,
                    "op_id": queued["op_id"],
                    "message": f"{norm_sym} {dir_up} 已进入同步队列，正在提交桌面端权威账本",
                },
                ensure_ascii=False,
            )
        ledger.ensure_initialized(cfg)
        trade = ledger.apply_user_trade(
            symbol=norm_sym,
            direction=dir_up,
            units=units_val,
            price=price_val,
            note=note or "android_local_exec",
            market=norm_mkt,
            op_id=op_id or None,
            source_device="android",
        )
        return json.dumps(
            {"success": True, "message": "本地记账成功", "trade": trade.__dict__},
            ensure_ascii=False,
        )
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def correct_cash_local(
    cash: float,
    t2_pending_cash: Optional[float] = None,
    op_id: str = "",
    base_account_version: Optional[int] = None,
    expected_server_id: str = "",
    expected_ledger_epoch: str = "",
) -> str:
    _require_init()
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        mode = _write_mode_or_raise(ledger)
        cash_val = float(cash)
        t2_val = float(t2_pending_cash) if t2_pending_cash is not None else None
        if not math.isfinite(cash_val) or cash_val < 0 or (t2_val is not None and (not math.isfinite(t2_val) or t2_val < 0)):
            raise ValueError("现金金额必须为非负有限数字")
        if mode == "outbox":
            queued = _enqueue_mobile_outbox_op(
                ledger,
                op_type="CORRECT_CASH",
                op_id=op_id,
                payload={"cash_cny": cash_val, "t2_pending_cash_cny": t2_val},
                expected_base_version=base_account_version,
                expected_server_id=expected_server_id,
                expected_ledger_epoch=expected_ledger_epoch,
            )
            return json.dumps(
                {
                    "success": True,
                    "queued": True,
                    "op_id": queued["op_id"],
                    "message": "现金修正已加入同步队列，正等待桌面端版本号校验并入账",
                },
                ensure_ascii=False,
            )
        # P1-7: Reject stale paired cash form submitted after unpairing
        if str(expected_server_id or "").strip() or str(expected_ledger_epoch or "").strip():
            raise ValueError("当前已解除桌面配对，请刷新设置页后再修改本地资金")
        ledger.ensure_initialized(cfg)
        ledger.correct_cash(
            account="real",
            cash=cash_val,
            t2_pending=t2_val,
        )
        return json.dumps({"success": True, "message": "可用现金/待交收现金修正成功"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def release_t2_cash_local(op_id: str = "") -> str:
    _require_init()
    cfg = _load_config_dict()
    ledger = _open_ledger()
    try:
        mode = _write_mode_or_raise(ledger)
        if mode == "outbox":
            queued = _enqueue_mobile_outbox_op(
                ledger,
                op_type="RELEASE_T2_CASH",
                op_id=op_id,
                payload={},
            )
            return json.dumps(
                {
                    "success": True,
                    "queued": True,
                    "op_id": queued["op_id"],
                    "message": "T+2 资金释放请求已加入同步队列",
                },
                ensure_ascii=False,
            )
        ledger.ensure_initialized(cfg)
        released = ledger.release_pending_t2_cash("real")
        return json.dumps({"success": True, "message": f"本地T+2资金已释放 ¥{released:.2f}"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def import_config_local(json_str: str) -> str:
    _require_init()
    try:
        cfg = json.loads(json_str)
        if not isinstance(cfg, dict):
            raise ValueError("配置必须是 JSON 对象")
        ledger = _open_ledger()
        try:
            _require_local_write_allowed(ledger)
            cfg.setdefault("ashare_allocation_model", "ashare_e30_cv_iv_v1")
            cfg.setdefault("ashare_shadow_model", "ashare_transaction_cost_regularized_v1")
            cfg.setdefault("ashare_shadow_cycles", 4)
            _save_config_dict(cfg)
            ledger.initialize_from_monitor_config(cfg, reset=True)
        finally:
            ledger.close()
        # Reset stale allocation & shadow P7 tracking state when importing a new baseline config
        for stale in (
            _allocation_state_path(),
            _behavioral_state_path(),
            _shadow_p7_alloc_state_path(),
            _shadow_p7_factor_state_path(),
            _shadow_p7_tracker_path(),
        ):
            try:
                if stale.exists():
                    stale.unlink()
            except OSError:
                pass
        return json.dumps({"success": True, "message": "本地配置导入并同步账本成功"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)


def export_config_local() -> str:
    _require_init()
    cfg = _load_config_dict()
    return json.dumps(cfg, ensure_ascii=False, indent=2)


def _format_actions_summary(actions: List[Dict[str, Any]], names: Dict[str, str]) -> str:
    if not actions:
        return "无操作"
    parts: List[str] = []
    for a in actions:
        sym = str(a.get("symbol") or "").upper()
        nm = names.get(sym, sym)
        direction = "买入" if str(a.get("direction") or "").upper() == "BUY" else "卖出"
        units = int(round(_safe_num(a.get("units"))))
        parts.append(f"{nm}({sym}) {direction}{units}股")
    return "、".join(parts)


def _comparison_orders(plan, trades, model, account, as_of):
    """Only pair the current plan with actual fills recorded since its creation."""
    if plan.get("model") != model or plan.get("account") != account:
        return {}
    if plan.get("week") != list(as_of.isocalendar()[:2]):
        return {}
    try:
        started = datetime.fromisoformat(plan["created_at"])
    except (KeyError, TypeError, ValueError):
        return {}
    net = {}
    for trade in trades:
        if account == "shadow_p7" and trade.get("source") != "shadow_p7":
            continue
        try:
            if datetime.fromisoformat(trade["ts"]) < started:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        symbol = str(trade.get("symbol") or "").upper()
        side = {"BUY": 1, "SELL": -1}.get(trade.get("direction"), 0)
        net[symbol] = net.get(symbol, 0.0) + side * _safe_num(trade.get("units"))
    return {
        symbol: {**order, "executed": net.get(symbol, 0.0)}
        for symbol, order in (plan.get("orders") or {}).items()
        if not (plan.get("exit_only") and order.get("selected"))
    }


def _comparison_progress(order, units):
    if not order or order.get("cancel_reason") or order.get("target_units") is None:
        return None
    executed = order["executed"]
    # An inventory correction is not a fill, even if it happens to match the target.
    if abs(_safe_num(order.get("initial_units")) + executed - units) > 0.001:
        return None
    return {"target_units": order["target_units"], "executed_units": executed}


def get_route_b_vs_p7_comparison_local() -> str:
    """Return Route B vs Original Production P7 daily return curve and holdings diff summary."""
    _require_init()
    try:
        from services.ashare_allocation import MODEL_KEY, ROUTE_B_MODEL_KEY, active_model_key, is_ashare, shadow_model_key
        from services.shadow_p7_tracker import _max_drawdown_pct

        cfg = _load_config_dict()
        primary_model = active_model_key(cfg)
        shadow_model = shadow_model_key(cfg)

        model_labels = {
            "ashare_e30_cv_iv_v1": "路线B (E30 + CV风控 + IV-NTZ)",
            "ashare_transaction_cost_regularized_v1": "原生产P7 (行为因子 + Top7保留)",
            "legacy": "旧版单股模式",
        }
        primary_label = model_labels.get(primary_model, primary_model)
        shadow_label = model_labels.get(shadow_model, shadow_model)

        paired_mode = False
        sync_kv_cmp: Dict[str, str] = {}
        try:
            ledger_chk = _open_ledger()
            try:
                paired_mode = _is_paired_mirror(ledger_chk)
                if paired_mode:
                    sync_kv_cmp = _read_sync_kv(ledger_chk.conn)
            finally:
                ledger_chk.close()
        except Exception:
            paired_mode = False
            sync_kv_cmp = {}
        auth_source = "desktop_mirror" if paired_mode else "local_standalone"
        mirror_at = sync_kv_cmp.get("desktop_strategy_mirror_at", "") if paired_mode else ""

        def waiting(message, can_start=False):
            return json.dumps({
                "success": True, "initialized": False, "waiting_message": message,
                "can_start": False if paired_mode else can_start,
                "authoritative_source": auth_source, "strategy_mirror_at": mirror_at,
                "primary_model": primary_model, "shadow_model": shadow_model,
                "holding_diffs": [], "operation_diffs": [], "daily_curve": [],
            }, ensure_ascii=False)

        if primary_model != ROUTE_B_MODEL_KEY or shadow_model != MODEL_KEY:
            return waiting(f"本机主模型：{primary_label}。当前未启用路线 B 实盘与 P7 影子对照。")
        try:
            tracker = json.loads(_shadow_p7_tracker_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tracker = {}
        if (not isinstance(tracker, dict) or not tracker.get("initialized")
                or tracker.get("invalidated_reason")
                or tracker.get("primary_model", primary_model) != primary_model
                or tracker.get("shadow_model", shadow_model) != shadow_model
                or not isinstance(tracker.get("shadow_holdings"), list)
                or _safe_num(tracker.get("shadow_cash"), -1) < 0
                or _safe_num(tracker.get("initial_equity")) <= 0):
            return waiting("本机暂无有效的 P7 影子账本。完成全量分析后建立对照。", True)

        ledger = _open_ledger()
        try:
            synced_cfg, real_holdings_cfg, watchlist_cfg, cash, t2_pending, fallback_total = _load_real_stocks_and_summary(
                ledger, cfg
            )
            real_holdings = ledger.list_holdings("real")
            real_trades_all = ledger.list_trades("real", limit=100000)
        finally:
            ledger.close()

        snap: Dict[str, Any] = {}
        if _snapshot_path().exists():
            try:
                snap = json.loads(_snapshot_path().read_text(encoding="utf-8"))
            except Exception:
                snap = {}

        name_map: Dict[str, str] = {}
        market_map: Dict[str, str] = {}
        price_map: Dict[str, float] = {}
        change_map: Dict[str, float] = {}

        for s in (real_holdings_cfg + watchlist_cfg + real_holdings):
            sym = str(s.get("symbol") or "").upper()
            if not sym:
                continue
            if s.get("name"):
                name_map[sym] = str(s["name"])
            if s.get("market"):
                market_map[sym] = str(s["market"]).lower()
            cost_val = _safe_num(s.get("cost"))
            if cost_val > 0 and sym not in price_map:
                price_map[sym] = cost_val

        for r in (snap.get("rows") or []):
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").upper()
            if not sym:
                continue
            if r.get("name"):
                name_map[sym] = str(r["name"])
            if r.get("market"):
                market_map[sym] = str(r["market"]).lower()
            p_obj = r.get("price") or {}
            cur_px = _safe_num(p_obj.get("current"))
            if cur_px > 0:
                price_map[sym] = cur_px
            change_map[sym] = _safe_num(p_obj.get("change_pct"))

        for sym, px in (tracker.get("last_known_prices") or {}).items():
            sym_u = str(sym).upper()
            val = _safe_num(px)
            if val > 0 and sym_u not in price_map:
                price_map[sym_u] = val

        for sh in (tracker.get("shadow_holdings") or []):
            if not isinstance(sh, dict):
                continue
            sym = str(sh.get("symbol") or "").upper()
            if sym and sh.get("name") and sym not in name_map:
                name_map[sym] = str(sh["name"])
            if sym and sh.get("market") and sym not in market_map:
                market_map[sym] = str(sh["market"]).lower()
            cb = _safe_num(sh.get("cost_basis"))
            if sym and cb > 0 and sym not in price_map:
                price_map[sym] = cb

        # Live portfolio metrics
        live_by_sym: Dict[str, Dict[str, Any]] = {}
        live_mv_total = 0.0
        for h in real_holdings:
            sym = str(h.get("symbol") or "").upper()
            units = _safe_num(h.get("units"))
            if units <= 0 or not sym:
                continue
            px = price_map.get(sym, _safe_num(h.get("cost")))
            mv = units * max(0.0, px)
            live_mv_total += mv
            live_by_sym[sym] = {
                "symbol": sym,
                "name": name_map.get(sym, str(h.get("name") or sym)),
                "market": market_map.get(sym, str(h.get("market") or "a").lower()),
                "units": units,
                "price": px,
                "market_value": mv,
            }
        live_equity = round(max(0.0, cash) + max(0.0, t2_pending) + live_mv_total, 2)
        if live_equity <= 0:
            live_equity = round(_safe_num(snap.get("total_assets_cny"), fallback_total), 2)

        daily_nav = tracker.get("daily_nav") or {}
        all_dates = sorted(daily_nav.keys())
        init_eq = _safe_num(tracker["initial_equity"])
        shadow_holdings = tracker["shadow_holdings"]
        shadow_cash = _safe_num(tracker["shadow_cash"])
        shadow_pending = _safe_num(tracker.get("shadow_pending_cash"))
        shadow_by_sym: Dict[str, Dict[str, Any]] = {}
        shadow_mv_total = 0.0
        for sh in shadow_holdings:
            sym = str(sh.get("symbol") or "").upper()
            units = _safe_num(sh.get("units"))
            if units <= 0 or not sym:
                continue
            px = price_map.get(sym, _safe_num(sh.get("cost_basis")))
            mv = units * max(0.0, px)
            shadow_mv_total += mv
            shadow_by_sym[sym] = {
                "symbol": sym,
                "name": name_map.get(sym, str(sh.get("name") or sym)),
                "market": market_map.get(sym, str(sh.get("market") or "a").lower()),
                "units": units,
                "price": px,
                "market_value": mv,
            }
        shadow_equity = round(max(0.0, shadow_cash) + max(0.0, shadow_pending) + shadow_mv_total, 2)

        # Build daily return curve
        daily_curve: List[Dict[str, Any]] = []
        if all_dates:
            for d in all_dates:
                entry = daily_nav.get(d) or {}
                l_eq = _safe_num(entry.get("live_equity"), live_equity)
                s_eq = _safe_num(entry.get("shadow_equity"), shadow_equity)
                l_ret = _safe_num(entry.get("live_return_pct"), (l_eq / init_eq - 1.0) * 100.0)
                s_ret = _safe_num(entry.get("shadow_return_pct"), (s_eq / init_eq - 1.0) * 100.0)
                daily_curve.append({
                    "date": str(d),
                    "live_equity": round(l_eq, 2),
                    "shadow_equity": round(s_eq, 2),
                    "live_return_pct": round(l_ret, 2),
                    "shadow_return_pct": round(s_ret, 2),
                    "diff_pp": round(l_ret - s_ret, 2),
                    "incomplete": bool(entry.get("incomplete", False)),
                })
            # Ensure at least 2 curve points from 0% baseline when tracking starts
            if daily_curve and (
                len(daily_curve) == 1
                or abs(daily_curve[0]["live_return_pct"]) > 1e-4
                or abs(daily_curve[0]["shadow_return_pct"]) > 1e-4
            ):
                daily_curve.insert(0, {
                    "date": "起点",
                    "live_equity": round(init_eq, 2),
                    "shadow_equity": round(init_eq, 2),
                    "live_return_pct": 0.0,
                    "shadow_return_pct": 0.0,
                    "diff_pp": 0.0,
                    "incomplete": False,
                })

        if daily_curve:
            live_end_eq = daily_curve[-1]["live_equity"]
            shadow_end_eq = daily_curve[-1]["shadow_equity"]
            live_ret_pct = round(daily_curve[-1]["live_return_pct"], 2)
            shadow_ret_pct = round(daily_curve[-1]["shadow_return_pct"], 2)
            live_dd_pct = round(_max_drawdown_pct([p["live_equity"] for p in daily_curve]), 2)
            shadow_dd_pct = round(_max_drawdown_pct([p["shadow_equity"] for p in daily_curve]), 2)
        else:
            live_end_eq = live_equity
            shadow_end_eq = shadow_equity
            live_ret_pct = round((live_end_eq / init_eq - 1.0) * 100.0, 2)
            shadow_ret_pct = round((shadow_end_eq / init_eq - 1.0) * 100.0, 2)
            live_dd_pct = 0.0
            shadow_dd_pct = 0.0

        ret_diff_pp = round(live_ret_pct - shadow_ret_pct, 2)
        dd_diff_pp = round(live_dd_pct - shadow_dd_pct, 2)

        # Read Route B & P7 factor states + allocation plans for detailed explanations
        rb_factor_state: Dict[str, Any] = {}
        if _behavioral_state_path().exists():
            try:
                rb_factor_state = json.loads(_behavioral_state_path().read_text(encoding="utf-8"))
            except Exception:
                rb_factor_state = {}
        p7_factor_state: Dict[str, Any] = {}
        if _shadow_p7_factor_state_path().exists():
            try:
                p7_factor_state = json.loads(_shadow_p7_factor_state_path().read_text(encoding="utf-8"))
            except Exception:
                p7_factor_state = {}

        rb_alloc_plan: Dict[str, Any] = {}
        if _allocation_state_path().exists():
            try:
                rb_alloc_raw = json.loads(_allocation_state_path().read_text(encoding="utf-8"))
                rb_alloc_plan = (rb_alloc_raw.get("accounts") or {}).get("real") or {}
            except Exception:
                rb_alloc_plan = {}
        p7_alloc_plan: Dict[str, Any] = {}
        if _shadow_p7_alloc_state_path().exists():
            try:
                p7_alloc_raw = json.loads(_shadow_p7_alloc_state_path().read_text(encoding="utf-8"))
                p7_alloc_plan = (p7_alloc_raw.get("accounts") or {}).get("shadow_p7") or {}
            except Exception:
                p7_alloc_plan = {}

        from core.ashare_behavioral_factor import E30_MODEL_KEY, LEGACY_MODEL_KEY

        rb_targets_map = (rb_factor_state.get("targets") or {}) if rb_factor_state.get("model") == E30_MODEL_KEY else {}
        p7_targets_map = (p7_factor_state.get("targets") or {}) if p7_factor_state.get("model") == LEGACY_MODEL_KEY else {}
        rb_selected_syms = {s.upper() for s, t in rb_targets_map.items() if t.get("selected")}
        p7_selected_syms = {s.upper() for s, t in p7_targets_map.items() if t.get("selected")}
        p7_rank_map = {
            s.upper(): int(t.get("retention_rank") or 0)
            for s, t in p7_targets_map.items()
            if int(t.get("retention_rank") or 0) > 0
        }
        as_of = datetime.now(_SHANGHAI_TZ)
        rb_orders = _comparison_orders(rb_alloc_plan, real_trades_all, primary_model, "real", as_of)
        p7_orders = _comparison_orders(
            p7_alloc_plan, tracker.get("shadow_trades") or [], shadow_model, "shadow_p7", as_of,
        )

        route_b_targets = sorted(
            [
                {
                    "symbol": s.upper(),
                    "name": name_map.get(s.upper(), s.upper()),
                    "selected": bool(t.get("selected")),
                    "retention_rank": int(t.get("retention_rank") or 0),
                    "target_weight_pct": round(_safe_num(t.get("target_weight_pct")), 1),
                }
                for s, t in rb_targets_map.items()
                if t.get("selected")
            ],
            key=lambda x: (-x["target_weight_pct"], x["symbol"]),
        )
        p7_targets = sorted(
            [
                {
                    "symbol": s.upper(),
                    "name": name_map.get(s.upper(), s.upper()),
                    "selected": bool(t.get("selected")),
                    "retention_rank": int(t.get("retention_rank") or 0),
                    "target_weight_pct": round(_safe_num(t.get("target_weight_pct")), 1),
                }
                for s, t in p7_targets_map.items()
                if t.get("selected") or int(t.get("retention_rank") or 0) > 0
            ],
            key=lambda x: (
                x["retention_rank"] if x["retention_rank"] > 0 else 99,
                -x["target_weight_pct"],
                x["symbol"],
            ),
        )

        # CV exposure metadata from Route B plan
        cv_raw = (rb_alloc_plan.get("cv_exposure") or {}) if rb_orders else {}
        cv_exposure = {
            "available": bool(cv_raw),
            "triggered": bool(cv_raw.get("triggered", False)),
            "fallback": bool(cv_raw.get("fallback", False)),
            "limit_pct": round(_safe_num(cv_raw.get("limit"), 0.95) * 100.0, 1) if cv_raw else 95.0,
            "cash_reserve_floor_pct": round(_safe_num(cv_raw.get("cash_reserve_floor"), 0.05) * 100.0, 1) if cv_raw else 5.0,
            "sigma20_pct": round(_safe_num(cv_raw.get("sigma20")) * 100.0, 2) if cv_raw.get("sigma20") is not None else 0.0,
            "sigma252_pct": round(_safe_num(cv_raw.get("sigma252")) * 100.0, 2) if cv_raw.get("sigma252") is not None else 0.0,
            "p80_pct": round(_safe_num(cv_raw.get("p80")) * 100.0, 2) if cv_raw.get("p80") is not None else 0.0,
            "as_of": str(cv_raw.get("as_of") or ""),
        }

        # Holdings diff calculation
        # Keep planned entries and completed exits visible even when both balances are zero.
        union_syms = sorted(set(live_by_sym) | set(shadow_by_sym) | {
            sym for orders in (rb_orders, p7_orders) for sym, order in orders.items()
            if order.get("initial_units") or order.get("target_units") or order["executed"]
        })
        holding_diffs: List[Dict[str, Any]] = []
        denom_live = max(live_equity, 1.0)
        denom_shadow = max(shadow_equity, 1.0)

        for sym in union_syms:
            l_info = live_by_sym.get(sym) or {}
            s_info = shadow_by_sym.get(sym) or {}
            l_units = round(_safe_num(l_info.get("units")), 2)
            s_units = round(_safe_num(s_info.get("units")), 2)
            l_mv = round(_safe_num(l_info.get("market_value")), 2)
            s_mv = round(_safe_num(s_info.get("market_value")), 2)
            l_wt = round(l_mv / denom_live * 100.0, 2)
            s_wt = round(s_mv / denom_shadow * 100.0, 2)
            u_diff = round(l_units - s_units, 2)
            w_diff = round(l_wt - s_wt, 2)
            mkt = str(l_info.get("market") or s_info.get("market") or market_map.get(sym, "a")).lower()
            nm = str(l_info.get("name") or s_info.get("name") or name_map.get(sym, sym))
            px = round(price_map.get(sym, _safe_num(l_info.get("price"), _safe_num(s_info.get("price")))), 3)
            chg = round(change_map.get(sym, 0.0), 2)

            p7_rank = p7_rank_map.get(sym, 0)
            in_rb = sym in rb_selected_syms
            in_p7 = sym in p7_selected_syms
            live_progress = _comparison_progress(rb_orders.get(sym), l_units)
            shadow_progress = _comparison_progress(p7_orders.get(sym), s_units)
            explanation = ""
            if not is_ashare({"symbol": sym, "market": mkt}):
                status, status_label = ("same" if not u_diff else "other"), "非 A 股"
            elif not l_units and not s_units:
                status, status_label = "same", "双方空仓"
            elif not s_units:
                status, status_label = "only_route_b", "仅路线 B 持有"
            elif not l_units:
                status, status_label = "only_p7", "仅 P7 持有"
            elif not u_diff:
                status, status_label = "same", "股数相同"
            elif u_diff > 0:
                status, status_label = "overweight_b", "路线 B 股数较多"
            else:
                status, status_label = "overweight_p7", "P7 股数较多"
            if live_progress:
                target = live_progress["target_units"]
                if target == 0 and l_units > 0:
                    explanation = "路线 B 目标为 0 股，当前仍有持仓。"
                elif target == 0 and live_progress["executed_units"] < 0:
                    explanation = "路线 B 已清仓。"
                elif target < l_units:
                    explanation = f"路线 B 计划减至 {target:.0f} 股，尚差 {l_units - target:.0f} 股。"
                elif target == l_units and live_progress["executed_units"] < 0:
                    explanation = f"路线 B 已减仓，保留 {l_units:.0f} 股。"

            holding_diffs.append({
                "symbol": sym,
                "name": nm,
                "market": mkt,
                "live_units": l_units,
                "shadow_units": s_units,
                "units_diff": u_diff,
                "live_progress": live_progress,
                "shadow_progress": shadow_progress,
                "live_weight_pct": l_wt,
                "shadow_weight_pct": s_wt,
                "weight_diff_pp": w_diff,
                "live_market_value": l_mv,
                "shadow_market_value": s_mv,
                "price": px,
                "change_pct": chg,
                "route_b_selected": in_rb,
                "p7_selected": in_p7,
                "p7_retention_rank": p7_rank,
                "status": status,
                "status_label": status_label,
                "explanation": explanation,
            })

        # Sort differing holdings first, then by weight spread
        priority_map = {"only_route_b": 0, "only_p7": 1, "overweight_b": 2, "overweight_p7": 3, "same": 4}
        holding_diffs.sort(
            key=lambda x: (priority_map.get(x["status"], 9), -abs(x["weight_diff_pp"]), x["symbol"])
        )

        # Build concise Chinese summary notes
        summary_notes: List[str] = []
        if tracker.get("desktop_imported_at"):
            summary_notes.append(f"P7 从电脑迁入（{tracker['desktop_imported_at'][:10]}），现由本机独立模拟。路线 B 持仓以手机账本为准。")
        summary_notes.append(f"路线 B 累计 {live_ret_pct:+.2f}%，P7 累计 {shadow_ret_pct:+.2f}%，相差 {ret_diff_pp:+.2f} 个百分点。")
        if cv_exposure["available"]:
            if cv_exposure["triggered"]:
                summary_notes.append(
                    f"CV 波动率风控触发：20日篮子波动 {cv_exposure['sigma20_pct']:.2f}% ≥ P80 阈值 {cv_exposure['p80_pct']:.2f}%，"
                    f"A股总仓位上限收缩至 {cv_exposure['limit_pct']:.1f}%（现金底线升至 {cv_exposure['cash_reserve_floor_pct']:.1f}%）。"
                )
            elif cv_exposure["fallback"]:
                summary_notes.append("CV 波动率窗口尚不足252日，暂按默认 95% 风险上限 / 交易模式现金底线运行。")
            else:
                summary_notes.append(
                    f"CV 波动率温和：20日波动 {cv_exposure['sigma20_pct']:.2f}% < P80 ({cv_exposure['p80_pct']:.2f}%)，维持 {cv_exposure['limit_pct']:.1f}% 满额预算。"
                )

        if rb_selected_syms and p7_selected_syms:
            only_b_sel = sorted(rb_selected_syms - p7_selected_syms)
            only_p7_sel = sorted(p7_selected_syms - rb_selected_syms)
            if only_b_sel or only_p7_sel:
                b_names = "、".join(name_map.get(s, s) for s in only_b_sel) or "无"
                p7_names = "、".join(name_map.get(s, s) for s in only_p7_sel) or "无"
                summary_notes.append(f"因子前四差异：路线B(E30) 独选 [{b_names}]；P7 前四独选 [{p7_names}]。")
            else:
                summary_notes.append("本周因子前四名单相同。")

        diff_count = sum(1 for d in holding_diffs if d["status"] != "same")
        live_cash_ratio = (cash / max(live_equity, 1.0)) * 100.0
        shadow_cash_ratio = (shadow_cash / max(shadow_equity, 1.0)) * 100.0
        summary_notes.append(
            f"当前共有 {diff_count} 只标的在持仓数量/占比上存在差异；现金占比：路线B {live_cash_ratio:.1f}% (¥{cash:,.0f}) vs P7 {shadow_cash_ratio:.1f}% (¥{shadow_cash:,.0f})。"
        )

        # Format operation diffs
        op_diffs_raw = list(tracker.get("operation_diffs") or [])[-20:]
        operation_diffs: List[Dict[str, Any]] = []
        for od in reversed(op_diffs_raw):
            l_act = od.get("live_actions") or []
            s_act = od.get("shadow_actions") or []
            l_sum = _format_actions_summary(l_act, name_map)
            s_sum = _format_actions_summary(s_act, name_map)
            l_syms = {str(a.get("symbol") or "").upper() for a in l_act}
            s_syms = {str(a.get("symbol") or "").upper() for a in s_act}
            if l_act and not s_act:
                note = "仅路线B产生调仓动作（E30严格前4/CV降仓触发或P7保留老仓观望）"
            elif s_act and not l_act:
                note = "仅P7产生调仓动作（影子按预期收益/门控调仓，路线B实盘维持不动）"
            elif l_syms != s_syms:
                note = "调仓标的池出现分化（E30 与旧因子或前4/前7留存规则不同）"
            else:
                note = "同向调仓但执行股数不同（逆波动锚定与 CV 限额 vs 换手成本正则差异）"
            operation_diffs.append({
                "date": str(od.get("date") or ""),
                "time": str(od.get("time") or ""),
                "week": str(od.get("week") or ""),
                "live_summary": l_sum,
                "shadow_summary": s_sum,
                "diff_note": note,
            })

        evaluation = tracker.get("evaluation") or {}
        reasons = list(evaluation.get("reasons") or [])
        if not reasons:
            if ret_diff_pp < 0:
                reasons.append(f"当前收益({live_ret_pct:+.2f}%)暂低于P7影子({shadow_ret_pct:+.2f}%)")
            if live_dd_pct < shadow_dd_pct - 1.0:
                reasons.append(f"最大回撤({live_dd_pct:.2f}%)深于P7({shadow_dd_pct:.2f}%)超过1pp")

        init_cursor = int(tracker.get("initial_trade_cursor", 0))
        live_trades_cnt = sum(1 for t in real_trades_all if int(t.get("id", 0)) > init_cursor)
        shadow_trades_cnt = sum(1 for t in tracker.get("shadow_trades", []) if t.get("source") == "shadow_p7")

        payload = {
            "success": True,
            "initialized": True,
            "primary_model": primary_model,
            "primary_label": primary_label,
            "shadow_model": shadow_model,
            "shadow_label": shadow_label,
            "start_date": str(tracker.get("start_date") or ""),
            "end_date": str(all_dates[-1] if all_dates else tracker.get("start_date") or ""),
            "completed_cycles": int(tracker.get("completed_cycles", 0)),
            "target_cycles": int(tracker.get("target_cycles", synced_cfg.get("ashare_shadow_cycles", 4)) or 4),
            "initial_equity_cny": round(init_eq, 2),
            "live_equity_cny": round(live_end_eq, 2),
            "shadow_equity_cny": round(shadow_end_eq, 2),
            "live_return_pct": live_ret_pct,
            "shadow_return_pct": shadow_ret_pct,
            "return_diff_pp": ret_diff_pp,
            "live_max_dd_pct": live_dd_pct,
            "shadow_max_dd_pct": shadow_dd_pct,
            "dd_diff_pp": dd_diff_pp,
            "live_cash_cny": round(cash, 2),
            "shadow_cash_cny": round(shadow_cash, 2),
            "live_trades": live_trades_cnt,
            "shadow_trades": shadow_trades_cnt,
            "below_expectation": bool(evaluation.get("below_expectation", False)) if evaluation else False,
            "reasons": reasons,
            "daily_curve": daily_curve,
            "holding_diffs": holding_diffs,
            "route_b_targets": route_b_targets,
            "p7_targets": p7_targets,
            "cv_exposure": cv_exposure,
            "summary_notes": summary_notes,
            "operation_diffs": operation_diffs,
            "authoritative_source": auth_source,
            "strategy_mirror_at": mirror_at,
        }
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        log.exception("get_route_b_vs_p7_comparison_local failed: %s", exc)
        return json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


def clear_cache_local(retention_months: int = 2) -> str:
    _require_init()
    assert _DATA_DIR is not None
    try:
        from db.market_store import MarketStore

        cutoff = (datetime.now() - timedelta(days=max(1, int(retention_months)) * 30)).strftime("%Y-%m-%d")
        store = MarketStore()
        try:
            with store._lock:
                cur = store.conn.execute("DELETE FROM daily_prices WHERE date < ?", (cutoff,))
                deleted_rows = cur.rowcount
                store.conn.commit()
        finally:
            store.close()

        return json.dumps(
            {"ok": True, "message": f"本地缓存清理完成，已移除 {deleted_rows} 条过期行情记录"},
            ensure_ascii=False,
        )
    except Exception as exc:
        return json.dumps({"ok": False, "message": f"清理失败: {exc}"}, ensure_ascii=False)


# ==========================================
# Phase 1A: Desktop Authoritative Sync Mirror
# ==========================================


def _read_sync_kv(conn: Any) -> Dict[str, str]:
    rows = conn.execute("SELECT key, value FROM sync_metadata").fetchall()
    return {str(r["key"]): str(r["value"]) for r in rows}


def get_sync_state_local() -> str:
    """Return mobile's current desktop-mirror checkpoint & real account summary."""
    _require_init()
    ledger = _open_ledger()
    try:
        with ledger._lock:
            kv = _read_sync_kv(ledger.conn)
            acct = ledger.conn.execute(
                "SELECT cash_cny, version, updated_at FROM accounts WHERE account = 'real'"
            ).fetchone()
            pending = ledger._pending_cash("real")
            h_cnt = ledger.conn.execute(
                "SELECT COUNT(*) AS n FROM holdings WHERE account = 'real' AND units > 0"
            ).fetchone()
            w_cnt = ledger.conn.execute(
                "SELECT COUNT(*) AS n FROM holdings WHERE account = 'real' AND units <= 0"
            ).fetchone()
            outbox_rows = ledger.conn.execute(
                "SELECT status, COUNT(*) AS n FROM mobile_outbox GROUP BY status"
            ).fetchall()
            outbox_counts = {str(r["status"]): int(r["n"]) for r in outbox_rows}
        return json.dumps(
            {
                "success": True,
                "paired": bool(kv.get("desktop_server_id")),
                "device_role": kv.get("desktop_device_role", "mobile_readonly"),
                "desktop_server_id": kv.get("desktop_server_id", ""),
                "desktop_ledger_epoch": kv.get("desktop_ledger_epoch", ""),
                "last_synced_seq": int(kv.get("desktop_last_synced_seq") or 0),
                "desktop_account_version": int(kv.get("desktop_account_version") or 0),
                "last_synced_at": kv.get("desktop_last_synced_at", ""),
                "cash_cny": round(float(acct["cash_cny"] if acct else 0.0), 2),
                "t2_pending_cash_cny": round(float(pending or 0.0), 2),
                "holdings_count": int(h_cnt["n"] if h_cnt else 0),
                "watchlist_count": int(w_cnt["n"] if w_cnt else 0),
                "pending_outbox_count": outbox_counts.get("PENDING", 0) + outbox_counts.get("SENDING", 0),
                "conflict_outbox_count": outbox_counts.get("CONFLICT", 0) + outbox_counts.get("INVALID", 0),
                "strategy_mirror_hash": kv.get("desktop_strategy_mirror_hash", ""),
                "strategy_mirror_at": kv.get("desktop_strategy_mirror_at", ""),
            },
            ensure_ascii=False,
        )
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def install_desktop_strategy_mirror_local(mirror_json: str) -> str:
    """Install desktop-authoritative Route B weekly plan, factor state, and Shadow P7 mirror (read-only)."""
    _require_init()
    from utils.safe_persistence import atomic_write_json

    try:
        payload = json.loads(mirror_json)
        if not isinstance(payload, dict):
            raise ValueError("无效的策略镜像载荷")
        rem_sid = str(payload.get("server_id") or "").strip()
        rem_epoch = str(payload.get("ledger_epoch") or "").strip()
        if not rem_sid or not rem_epoch:
            raise ValueError("策略镜像缺少 server_id 或 ledger_epoch")

        sections = {
            "ashare_allocation_state": _allocation_state_path(),
            "behavioral_factor_state": _behavioral_state_path(),
            "shadow_p7_ab_tracker": _shadow_p7_tracker_path(),
            "shadow_p7_allocation_state": _shadow_p7_alloc_state_path(),
            "shadow_p7_behavioral_factor_state": _shadow_p7_factor_state_path(),
            "route_b_vs_p7_report": _shadow_p7_report_json_path(),
        }
        for key in sections:
            if key not in payload or not isinstance(payload[key], dict):
                raise ValueError(f"策略镜像字段 {key} 缺失或不是对象")

        # Validate JSON serialization up front before mutating any local file
        for key in sections:
            if payload[key]:
                json.dumps(payload[key], ensure_ascii=False)

        ledger = _open_ledger()
        try:
            with ledger._lock:
                kv = _read_sync_kv(ledger.conn)
                local_sid = kv.get("desktop_server_id", "").strip()
                local_epoch = kv.get("desktop_ledger_epoch", "").strip()
                if not local_sid or not local_epoch:
                    raise ValueError("当前未配对桌面账本，拒绝安装策略镜像")
                if rem_sid != local_sid or rem_epoch != local_epoch:
                    raise ValueError("策略镜像来源与当前桌面账本身份/世代不匹配")

            # Capture exact pre-install state so partial multi-file failure rolls back cleanly
            backups: Dict[Path, Optional[bytes]] = {}
            for path in sections.values():
                backups[path] = path.read_bytes() if path.exists() else None

            applied_paths: List[Path] = []
            updated_files: List[str] = []
            now_sync = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
            mirror_hash = str(payload.get("mirror_hash") or "").strip()
            meta = payload.get("strategy_meta") if isinstance(payload.get("strategy_meta"), dict) else {}
            plan_rev = str(meta.get("plan_revision") or "")
            try:
                for key, path in sections.items():
                    data = payload[key]
                    if data:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        applied_paths.append(path)
                        atomic_write_json(path, data)
                        updated_files.append(path.name)
                    elif path.exists():
                        applied_paths.append(path)
                        path.unlink(missing_ok=True)
                        updated_files.append(f"removed:{path.name}")

                with ledger._lock:
                    with ledger.conn:
                        ledger.conn.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_strategy_mirror_hash', ?)",
                            (mirror_hash,),
                        )
                        ledger.conn.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_strategy_mirror_at', ?)",
                            (now_sync,),
                        )
            except Exception:
                # Roll back all modified strategy files to pre-install bytes / absence
                for path in reversed(applied_paths):
                    prev_bytes = backups.get(path)
                    try:
                        if prev_bytes is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            tmp_rb = path.parent / f".{path.name}.rollback.tmp"
                            tmp_rb.write_bytes(prev_bytes)
                            tmp_rb.replace(path)
                    except OSError:
                        log.exception("策略镜像回滚失败: %s", path)
                raise

            return json.dumps(
                {
                    "success": True,
                    "mirror_hash": mirror_hash,
                    "plan_revision": plan_rev,
                    "updated_files": updated_files,
                },
                ensure_ascii=False,
            )
        finally:
            ledger.close()
    except Exception as exc:
        log.exception("install_desktop_strategy_mirror_local failed: %s", exc)
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)


def clear_sync_metadata_local(purge_outbox: bool = False) -> str:
    """Exit paired mirror mode; retain unconfirmed outbox rows unless purge_outbox=True."""
    _require_init()
    ledger = _open_ledger()
    try:
        with ledger._lock:
            ledger.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = ledger.conn.cursor()
                cur.execute("DELETE FROM sync_metadata WHERE key LIKE 'desktop_%'")
                if purge_outbox:
                    cur.execute("DELETE FROM mobile_outbox")
                else:
                    cur.execute(
                        """UPDATE mobile_outbox
                           SET status = 'CONFLICT',
                               error_code = 'AUTH_REVOKED',
                               error_message = '设备授权已失效，操作已保留在本地队列；重新配对同一桌面账本后可核对重试'
                           WHERE status IN ('PENDING', 'SENDING')"""
                    )
                cur.execute(
                    "UPDATE accounts SET initialized_from = 'local_unpaired' WHERE account = 'real' AND initialized_from = 'desktop_sync'"
                )
                ledger.conn.commit()
            except Exception:
                ledger.conn.rollback()
                raise
        return json.dumps({"success": True, "paired": False}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def _refresh_mobile_config_and_snapshot_after_sync(
    ledger: Any,
    config_meta: Optional[Dict[str, Any]] = None,
    *,
    strict_materialization: bool = False,
) -> Dict[str, Any]:
    cfg = _load_config_dict()
    if isinstance(config_meta, dict):
        if config_meta.get("trading_mode"):
            from jobs.trading_mode import normalize_trading_mode

            cfg["trading_mode"] = normalize_trading_mode(config_meta["trading_mode"])
        if float(config_meta.get("total_assets") or 0.0) > 0:
            cfg["total_assets"] = float(config_meta["total_assets"])
        if config_meta.get("allocation_model"):
            cfg["ashare_allocation_model"] = str(config_meta["allocation_model"])
        if config_meta.get("shadow_model"):
            cfg["ashare_shadow_model"] = str(config_meta["shadow_model"])
    if _is_paired_mirror(ledger):
        real_holdings = ledger.list_holdings("real")
        if not real_holdings:
            cfg["holdings"] = []
            cfg["watchlist"] = []
    _save_config_dict(cfg)
    if strict_materialization:
        ledger._publish_account_views(_config_path(), _snapshot_path())
        return json.loads(_snapshot_path().read_text(encoding="utf-8"))
    ledger.sync_to_config_and_snapshot()
    if _snapshot_path().exists():
        try:
            return json.loads(_snapshot_path().read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def install_desktop_sync_snapshot_local(snapshot_json: str) -> str:
    """Atomically install desktop's authoritative Phase 1A real-account baseline snapshot."""
    import sqlite3

    _require_init()
    try:
        payload = json.loads(snapshot_json)
        required_keys = ("server_id", "ledger_epoch", "snapshot_seq", "account_version", "cash_cny", "holdings")
        if (
            not isinstance(payload, dict)
            or any(k not in payload or payload.get(k) is None for k in required_keys)
            or not isinstance(payload.get("holdings"), list)
        ):
            raise ValueError("无效的桌面同步快照载荷")
        server_id = str(payload["server_id"] or "").strip()
        ledger_epoch = str(payload["ledger_epoch"] or "").strip()
        if not server_id or not ledger_epoch:
            raise ValueError("无效的桌面同步快照载荷：缺少 server_id 或 ledger_epoch")
        if isinstance(payload["snapshot_seq"], bool) or isinstance(payload["account_version"], bool):
            raise ValueError("无效的桌面同步快照载荷")
        snapshot_seq = int(payload["snapshot_seq"])
        acct_ver = int(payload["account_version"])
        cash_cny = float(payload["cash_cny"])
        if snapshot_seq < 0 or acct_ver < 1 or not math.isfinite(cash_cny) or cash_cny < 0:
            raise ValueError("无效的桌面同步快照载荷")
        init_eq_raw = payload.get("initial_equity_cny")
        init_eq = float(init_eq_raw) if init_eq_raw is not None else cash_cny
        if not math.isfinite(init_eq) or init_eq < 0:
            raise ValueError("无效的桌面同步快照载荷")
        updated_at = str(payload.get("updated_at") or datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds"))
        holdings = payload["holdings"]
        deleted_holdings_raw = payload.get("deleted_holdings")
        settlements_raw = payload.get("cash_settlements")
        trades_raw = payload.get("trades")
        if deleted_holdings_raw is not None and not isinstance(deleted_holdings_raw, list):
            raise ValueError("无效的桌面同步快照载荷：deleted_holdings 必须为列表")
        if settlements_raw is not None and not isinstance(settlements_raw, list):
            raise ValueError("无效的桌面同步快照载荷：cash_settlements 必须为列表")
        if trades_raw is not None and not isinstance(trades_raw, list):
            raise ValueError("无效的桌面同步快照载荷：trades 必须为列表")
        deleted_holdings = list(deleted_holdings_raw or [])
        settlements = list(settlements_raw or [])
        trades = list(trades_raw or [])
        for h in holdings:
            if not isinstance(h, dict):
                raise ValueError("无效的持仓快照记录")
            h_units = float(h.get("units") or 0.0)
            h_cost = float(h.get("avg_cost") or 0.0)
            if "min_lot_size" in h and h["min_lot_size"] is not None:
                raw_lot = h["min_lot_size"]
                if type(raw_lot) is not int or raw_lot < 1:
                    raise ValueError("无效的持仓 min_lot_size 字段")
                h_lot = raw_lot
            else:
                h_lot = 100
            if not math.isfinite(h_units) or not math.isfinite(h_cost) or h_units < 0 or h_cost < 0 or h_lot < 1:
                raise ValueError("无效的持仓数值字段")
        for st in settlements:
            if not isinstance(st, dict):
                raise ValueError("无效的待交收记录")
            st_amt = float(st.get("amount_cny") or 0.0)
            if not math.isfinite(st_amt) or st_amt < 0:
                raise ValueError("无效的待交收金额")
        for t in trades:
            if not isinstance(t, dict):
                raise ValueError("无效的成交快照记录")
            t_units = float(t.get("units") or 0.0)
            t_price = float(t.get("price") or 0.0)
            t_delta = float(t.get("cash_delta") or 0.0)
            if not (math.isfinite(t_units) and math.isfinite(t_price) and math.isfinite(t_delta)):
                raise ValueError("无效的成交数值字段")
        now_sync = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")

        ledger = _open_ledger()
        backup_conn: Optional[sqlite3.Connection] = None
        try:
            was_already_paired = _is_paired_mirror(ledger)
            if not was_already_paired:
                backup_conn = sqlite3.connect(":memory:")
                with ledger._lock:
                    ledger.conn.backup(backup_conn)
            with ledger._lock:
                ledger.conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = ledger.conn.cursor()
                    cur.execute(
                        """INSERT INTO accounts
                           (account, cash_cny, initial_equity_cny, initialized_from, version, created_at, updated_at)
                           VALUES ('real', ?, ?, 'desktop_sync', ?, ?, ?)
                           ON CONFLICT(account) DO UPDATE SET
                             cash_cny = excluded.cash_cny,
                             initial_equity_cny = excluded.initial_equity_cny,
                             initialized_from = 'desktop_sync',
                             version = excluded.version,
                             updated_at = excluded.updated_at""",
                        (cash_cny, init_eq, acct_ver, now_sync, updated_at),
                    )
                    # Ensure committee row exists too so schema invariants remain valid
                    cur.execute(
                        """INSERT OR IGNORE INTO accounts
                           (account, cash_cny, initial_equity_cny, initialized_from, version, created_at, updated_at)
                           VALUES ('committee', ?, ?, 'desktop_sync', 1, ?, ?)""",
                        (cash_cny, init_eq, now_sync, updated_at),
                    )
                    cur.execute("DELETE FROM holdings WHERE account = 'real'")
                    cur.execute("DELETE FROM deleted_holdings WHERE account = 'real'")
                    for dh in deleted_holdings:
                        dsym = str(dh.get("symbol") or "").strip().upper()
                        if not dsym:
                            continue
                        cur.execute(
                            """INSERT OR REPLACE INTO deleted_holdings (account, symbol, deleted_at)
                               VALUES ('real', ?, ?)""",
                            (dsym, str(dh.get("deleted_at") or now_sync)),
                        )
                    for h in holdings:
                        sym = str(h.get("symbol") or "").strip().upper()
                        if not sym:
                            continue
                        cur.execute(
                            """INSERT INTO holdings
                               (account, symbol, name, market, sector, industry, units, avg_cost,
                                cost_currency, min_lot_size, version)
                               VALUES ('real', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                sym,
                                str(h.get("name") or sym),
                                str(h.get("market") or "a").lower(),
                                str(h.get("sector") or ""),
                                str(h.get("industry") or ""),
                                float(h.get("units") or 0.0),
                                float(h.get("avg_cost") or 0.0),
                                str(h.get("cost_currency") or "CNY"),
                                int(h.get("min_lot_size") or 100),
                                int(h.get("version") or 1),
                            ),
                        )
                    # P0-F: Relocate any existing local settlement colliding on desktop's settlement PK
                    # (covers committee rows AND historical settled/cleared real rows), and decouple
                    # mobile trades.id PK from desktop server_trade_id!
                    cur.execute("DELETE FROM trades WHERE account = 'real'")
                    trade_id_map: Dict[int, int] = {}
                    for t in trades:
                        srv_tid = int(t.get("server_trade_id") or t.get("id") or 0)
                        t_cur = cur.execute(
                            """INSERT INTO trades
                               (ts, trade_date, account, symbol, direction, units, price, cash_delta,
                                source, verdict, confidence, note, decision_id, idempotency_key,
                                server_trade_id, op_id, executed_at)
                               VALUES (?, ?, 'real', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                str(t.get("ts") or now_sync),
                                str(t.get("trade_date") or "")[:10],
                                str(t.get("symbol") or "").upper(),
                                str(t.get("direction") or "BUY").upper(),
                                float(t.get("units") or 0.0),
                                float(t.get("price") or 0.0),
                                float(t.get("cash_delta") or 0.0),
                                str(t.get("source") or "desktop_sync"),
                                t.get("verdict"),
                                t.get("confidence"),
                                t.get("note") or "",
                                t.get("decision_id"),
                                t.get("idempotency_key"),
                                srv_tid if srv_tid > 0 else None,
                                t.get("op_id"),
                                t.get("executed_at"),
                            ),
                        )
                        if srv_tid > 0 and t_cur.lastrowid:
                            trade_id_map[srv_tid] = int(t_cur.lastrowid)
                    cur.execute("DELETE FROM cash_settlements WHERE account = 'real' AND status = 'pending'")
                    expected_real_t2 = 0.0
                    for st in settlements:
                        st_id = st.get("id")
                        if st_id is not None:
                            clash = cur.execute(
                                """SELECT account, symbol, amount_cny, trade_date, settle_date,
                                          source, status, created_at, settled_at, trade_id
                                   FROM cash_settlements WHERE id = ?""",
                                (st_id,),
                            ).fetchone()
                            if clash is not None:
                                # Relocate the colliding local row (committee or historical real) to a new autoincrement id
                                cur.execute("DELETE FROM cash_settlements WHERE id = ?", (st_id,))
                                cur.execute(
                                    """INSERT INTO cash_settlements
                                       (account, symbol, amount_cny, trade_date, settle_date,
                                        source, status, created_at, settled_at, trade_id)
                                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                    (
                                        clash["account"],
                                        clash["symbol"],
                                        clash["amount_cny"],
                                        clash["trade_date"],
                                        clash["settle_date"],
                                        clash["source"],
                                        clash["status"],
                                        clash["created_at"],
                                        clash["settled_at"],
                                        clash["trade_id"],
                                    ),
                                )
                        st_amt = float(st.get("amount_cny") or 0.0)
                        expected_real_t2 += st_amt
                        raw_tid = st.get("trade_id")
                        mapped_tid = trade_id_map.get(int(raw_tid), raw_tid) if raw_tid is not None else None
                        cur.execute(
                            """INSERT INTO cash_settlements
                               (id, account, symbol, amount_cny, trade_date, settle_date, source, status, created_at, settled_at, trade_id)
                               VALUES (?, 'real', ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                            (
                                st_id,
                                str(st.get("symbol") or ""),
                                st_amt,
                                str(st.get("trade_date") or ""),
                                str(st.get("settle_date") or ""),
                                str(st.get("source") or "desktop_sync"),
                                str(st.get("created_at") or now_sync),
                                st.get("settled_at"),
                                mapped_tid,
                            ),
                        )
                    actual_real_t2_row = cur.execute(
                        "SELECT COALESCE(SUM(amount_cny), 0.0) AS total FROM cash_settlements WHERE account = 'real' AND status = 'pending'"
                    ).fetchone()
                    actual_real_t2 = float(actual_real_t2_row["total"] if actual_real_t2_row else 0.0)
                    if abs(actual_real_t2 - expected_real_t2) >= 0.01:
                        raise ValueError(
                            f"待交收资金快照校验失败 (actual={actual_real_t2:.2f}, expected={expected_real_t2:.2f})"
                        )
                    for k, v in (
                        ("desktop_server_id", server_id),
                        ("desktop_ledger_epoch", ledger_epoch),
                        ("desktop_last_synced_seq", str(snapshot_seq)),
                        ("desktop_account_version", str(acct_ver)),
                        ("desktop_last_synced_at", now_sync),
                    ):
                        cur.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES (?, ?)",
                            (k, v),
                        )
                    dev_role = str(payload.get("device_role") or payload.get("role") or "").strip()
                    if dev_role:
                        cur.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_device_role', ?)",
                            (dev_role,),
                        )
                    # P0-2 / P0-B: Never silently replay PENDING operations across different or blank server_id / ledger_epoch
                    cur.execute(
                        """UPDATE mobile_outbox
                           SET status = 'CONFLICT',
                               error_code = 'EPOCH_MISMATCH',
                               error_message = '桌面端账本世代或服务器已变更，请核对最新持仓/资金后选择按新账本重试或放弃',
                               updated_at = ?
                           WHERE status IN ('PENDING', 'SENDING')
                             AND (COALESCE(server_id, '') != ? OR COALESCE(ledger_epoch, '') != ?)""",
                        (now_sync, server_id, ledger_epoch),
                    )
                    ledger.conn.commit()
                except Exception:
                    ledger.conn.rollback()
                    raise

            try:
                snapshot = _refresh_mobile_config_and_snapshot_after_sync(
                    ledger,
                    config_meta=payload.get("config_meta"),
                    strict_materialization=True,
                )
            except Exception:
                # During INITIAL pairing, restore full pre-existing SQLite state (trades, holdings, cash, unpaired meta).
                # Already-paired devices keep mirror protection until snapshot recovery succeeds or explicit unpair runs.
                if not was_already_paired and backup_conn is not None:
                    try:
                        with ledger._lock:
                            if ledger.conn.in_transaction:
                                ledger.conn.rollback()
                            backup_conn.backup(ledger.conn)
                    except Exception:
                        log.exception("Failed to restore pre-pairing SQLite backup after snapshot error")
                elif not was_already_paired:
                    try:
                        with ledger._lock:
                            ledger.conn.execute("BEGIN IMMEDIATE")
                            ledger.conn.execute("DELETE FROM sync_metadata WHERE key LIKE 'desktop_%'")
                            ledger.conn.execute(
                                "UPDATE accounts SET initialized_from = 'local_unpaired' WHERE account = 'real' AND initialized_from = 'desktop_sync'"
                            )
                            ledger.conn.commit()
                    except Exception:
                        log.exception("Failed to rollback desktop_server_id after snapshot error")
                raise
            return json.dumps(
                {
                    "success": True,
                    "last_synced_seq": snapshot_seq,
                    "account_version": acct_ver,
                    "ledger_epoch": ledger_epoch,
                    "snapshot": snapshot,
                },
                ensure_ascii=False,
            )
        finally:
            if backup_conn is not None:
                backup_conn.close()
            ledger.close()
    except Exception as exc:
        log.exception("install_desktop_sync_snapshot_local failed: %s", exc)
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)


def apply_desktop_sync_events_local(pull_json: str) -> str:
    """Apply incremental read-only events from desktop /api/sync/pull atomically."""
    _require_init()
    try:
        payload = json.loads(pull_json)
        if not isinstance(payload, dict):
            raise ValueError("无效的桌面增量事件载荷")
        events = list(payload.get("events") or [])
        remote_epoch = str(payload.get("ledger_epoch") or "")
        remote_server_id = str(payload.get("server_id") or "")
        has_more = bool(payload.get("has_more", False))
        now_sync = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")

        ledger = _open_ledger()
        try:
            applied_count = 0
            needs_full_snapshot = False
            last_seq = 0
            latest_acct_ver = 0
            with ledger._lock:
                kv = _read_sync_kv(ledger.conn)
                local_epoch = kv.get("desktop_ledger_epoch", "")
                local_server_id = kv.get("desktop_server_id", "")
                last_seq = int(kv.get("desktop_last_synced_seq") or 0)
                latest_acct_ver = int(kv.get("desktop_account_version") or 0)
                initial_seq = last_seq
                initial_acct_ver = latest_acct_ver
                if not local_epoch or (remote_epoch and remote_epoch != local_epoch) or (
                    remote_server_id and local_server_id and remote_server_id != local_server_id
                ):
                    return json.dumps(
                        {
                            "success": True,
                            "needs_full_snapshot": True,
                            "applied_count": 0,
                            "last_synced_seq": last_seq,
                            "has_more": False,
                        },
                        ensure_ascii=False,
                    )

                ledger.conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = ledger.conn.cursor()
                    for ev in sorted(events, key=lambda x: int(x.get("seq") or 0)):
                        seq = int(ev.get("seq") or 0)
                        if seq <= last_seq:
                            continue
                        ev_type = str(ev.get("event_type") or "")
                        acct = str(ev.get("account") or "")
                        acct_ver = int(ev.get("account_version") or latest_acct_ver)
                        ev_data = ev.get("payload") or {}
                        if acct == "real":
                            if ev_type == "LEDGER_EPOCH_RESET":
                                needs_full_snapshot = True
                                break
                            elif ev_type == "TRADE_RECORDED":
                                sym = str(ev_data.get("symbol") or "").upper()
                                mkt = str(ev_data.get("market") or "a").lower()
                                srv_tid = int(ev_data.get("server_trade_id") or ev_data.get("trade_id") or 0)
                                new_units = float(ev_data.get("new_units") or 0.0)
                                new_avg = float(ev_data.get("new_avg_cost") or 0.0)
                                new_cash = float(ev_data.get("new_cash_cny") or 0.0)
                                cur.execute(
                                    "DELETE FROM deleted_holdings WHERE account = 'real' AND UPPER(symbol) = ?",
                                    (sym,),
                                )
                                cur.execute(
                                    """INSERT INTO holdings
                                       (account, symbol, name, market, sector, industry, units, avg_cost,
                                        cost_currency, min_lot_size, version)
                                       VALUES ('real', ?, ?, ?, '', '', ?, ?, 'CNY', 100, 1)
                                       ON CONFLICT(account, symbol) DO UPDATE SET
                                         units = excluded.units,
                                         avg_cost = excluded.avg_cost,
                                         market = excluded.market,
                                         version = COALESCE(holdings.version, 1) + 1""",
                                    (sym, sym, mkt, new_units, new_avg),
                                )
                                cur.execute(
                                    "UPDATE accounts SET cash_cny = ?, version = ?, updated_at = ? WHERE account = 'real'",
                                    (new_cash, acct_ver, now_sync),
                                )
                                if ev_data.get("settlement_id") and ev_data.get("settle_date"):
                                    sid = int(ev_data["settlement_id"])
                                    exp_amt = float(ev_data.get("units") or 0.0) * float(ev_data.get("price") or 0.0)
                                    exp_settle = str(ev_data["settle_date"])
                                    existing_st = cur.execute(
                                        """SELECT account, symbol, amount_cny, settle_date, status
                                           FROM cash_settlements WHERE id = ?""",
                                        (sid,),
                                    ).fetchone()
                                    if existing_st is not None:
                                        if (
                                            str(existing_st["account"]) != "real"
                                            or str(existing_st["symbol"] or "").upper() != sym
                                            or abs(float(existing_st["amount_cny"] or 0.0) - exp_amt) >= 0.01
                                            or str(existing_st["settle_date"] or "") != exp_settle
                                            or str(existing_st["status"] or "") != "pending"
                                        ):
                                            needs_full_snapshot = True
                                            break
                                    else:
                                        cur.execute(
                                            """INSERT INTO cash_settlements
                                               (id, account, symbol, amount_cny, trade_date, settle_date, source, status, created_at, trade_id)
                                               VALUES (?, 'real', ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                                            (
                                                sid,
                                                sym,
                                                exp_amt,
                                                str(ev_data.get("trade_date") or "")[:10],
                                                exp_settle,
                                                str(ev_data.get("source") or "desktop_sync"),
                                                now_sync,
                                                srv_tid if srv_tid > 0 else None,
                                            ),
                                        )
                                dup = cur.execute(
                                    "SELECT 1 FROM trades WHERE account = 'real' AND (server_trade_id = ? OR (idempotency_key IS NOT NULL AND idempotency_key = ?))",
                                    (srv_tid, ev_data.get("idempotency_key")),
                                ).fetchone()
                                if not dup:
                                    cur.execute(
                                        """INSERT INTO trades
                                           (ts, trade_date, account, symbol, direction, units, price, cash_delta,
                                            source, note, decision_id, idempotency_key, server_trade_id, op_id, executed_at)
                                           VALUES (?, ?, 'real', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                        (
                                            str(ev.get("created_at") or now_sync),
                                            str(ev_data.get("trade_date") or "")[:10],
                                            sym,
                                            str(ev_data.get("direction") or "BUY").upper(),
                                            float(ev_data.get("units") or 0.0),
                                            float(ev_data.get("price") or 0.0),
                                            float(ev_data.get("cash_delta") or 0.0),
                                            str(ev_data.get("source") or "desktop_sync"),
                                            str(ev_data.get("note") or "desktop_sync"),
                                            ev_data.get("decision_id"),
                                            ev_data.get("idempotency_key"),
                                            srv_tid if srv_tid > 0 else None,
                                            ev_data.get("op_id"),
                                            ev_data.get("executed_at"),
                                        ),
                                    )
                            elif ev_type == "CASH_SETTLED":
                                sids = list(ev_data.get("settlement_ids") or [])
                                if not sids:
                                    needs_full_snapshot = True
                                    break
                                missing_sid = False
                                for sid in sids:
                                    upd = cur.execute(
                                        """UPDATE cash_settlements SET status = 'settled', settled_at = ?
                                           WHERE id = ? AND account = 'real' AND status = 'pending'""",
                                        (now_sync, int(sid)),
                                    )
                                    if upd.rowcount != 1:
                                        missing_sid = True
                                        break
                                if missing_sid:
                                    needs_full_snapshot = True
                                    break
                                if "t2_pending_cash_cny" not in ev_data or ev_data.get("t2_pending_cash_cny") is None:
                                    needs_full_snapshot = True
                                    break
                                cur_pending_after = ledger._pending_cash("real")
                                if abs(cur_pending_after - float(ev_data["t2_pending_cash_cny"])) >= 0.01:
                                    needs_full_snapshot = True
                                    break
                                cur.execute(
                                    "UPDATE accounts SET cash_cny = ?, version = ?, updated_at = ? WHERE account = 'real'",
                                    (float(ev_data.get("cash_cny") or 0.0), acct_ver, now_sync),
                                )
                            elif ev_type == "CASH_CORRECTED":
                                cur_pending = ledger._pending_cash("real")
                                target_pending = float(ev_data.get("t2_pending_cash_cny") or 0.0)
                                if abs(cur_pending - target_pending) >= 0.01:
                                    needs_full_snapshot = True
                                    break
                                cur.execute(
                                    "UPDATE accounts SET cash_cny = ?, version = ?, updated_at = ? WHERE account = 'real'",
                                    (float(ev_data.get("cash_cny") or 0.0), acct_ver, now_sync),
                                )
                            elif ev_type in {"HOLDING_ADDED", "HOLDING_METADATA_UPDATED", "HOLDING_UPDATED"}:
                                sym = str(ev_data.get("symbol") or ev.get("entity_id") or "").upper()
                                if ev_type == "HOLDING_ADDED":
                                    cur.execute(
                                        "DELETE FROM deleted_holdings WHERE account = 'real' AND UPPER(symbol) = ?",
                                        (sym,),
                                    )
                                    cur.execute(
                                        """INSERT OR IGNORE INTO holdings
                                           (account, symbol, name, market, sector, industry, units, avg_cost,
                                            cost_currency, min_lot_size, version)
                                           VALUES ('real', ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, 1)""",
                                        (
                                            sym,
                                            str(ev_data.get("name") or sym),
                                            str(ev_data.get("market") or "a").lower(),
                                            str(ev_data.get("sector") or ""),
                                            str(ev_data.get("industry") or ""),
                                            float(ev_data.get("units") or 0.0),
                                            float(ev_data.get("avg_cost") or 0.0),
                                            int(ev_data.get("min_lot_size") or 100),
                                        ),
                                    )
                                elif ev_type == "HOLDING_METADATA_UPDATED":
                                    cur.execute(
                                        """UPDATE holdings SET name = ?, market = ?, sector = ?, industry = ?, min_lot_size = ?
                                           WHERE account = 'real' AND UPPER(symbol) = ?""",
                                        (
                                            str(ev_data.get("name") or sym),
                                            str(ev_data.get("market") or "a").lower(),
                                            str(ev_data.get("sector") or ""),
                                            str(ev_data.get("industry") or ""),
                                            int(ev_data.get("min_lot_size") or 100),
                                            sym,
                                        ),
                                    )
                                else:
                                    cur.execute(
                                        "UPDATE holdings SET units = ?, avg_cost = ? WHERE account = 'real' AND UPPER(symbol) = ?",
                                        (float(ev_data.get("units") or 0.0), float(ev_data.get("avg_cost") or 0.0), sym),
                                    )
                                cur.execute(
                                    "UPDATE accounts SET version = ?, updated_at = ? WHERE account = 'real'",
                                    (acct_ver, now_sync),
                                )
                            elif ev_type == "HOLDING_DELETED":
                                sym = str(ev_data.get("symbol") or ev.get("entity_id") or "").upper()
                                cur.execute(
                                    "DELETE FROM holdings WHERE account = 'real' AND UPPER(symbol) = ?",
                                    (sym,),
                                )
                                cur.execute(
                                    "INSERT OR REPLACE INTO deleted_holdings (account, symbol, deleted_at) VALUES ('real', ?, ?)",
                                    (sym, now_sync),
                                )
                                cur.execute(
                                    "UPDATE accounts SET version = ?, updated_at = ? WHERE account = 'real'",
                                    (acct_ver, now_sync),
                                )
                            ev_op_id = str(ev.get("op_id") or "").strip()
                            if ev_op_id and local_server_id and local_epoch:
                                cur.execute(
                                    """UPDATE mobile_outbox
                                       SET status = 'ACKED', server_seq = ?, updated_at = ?
                                       WHERE op_id = ?
                                         AND status IN ('PENDING', 'SENDING')
                                         AND server_id = ?
                                         AND ledger_epoch = ?""",
                                    (seq, now_sync, ev_op_id, local_server_id, local_epoch),
                                )
                            latest_acct_ver = acct_ver
                        last_seq = seq
                        applied_count += 1
                    if needs_full_snapshot:
                        ledger.conn.rollback()
                        applied_count = 0
                        last_seq = initial_seq
                        latest_acct_ver = initial_acct_ver
                        has_more = False
                    else:
                        cur.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_last_synced_seq', ?)",
                            (str(last_seq),),
                        )
                        cur.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_account_version', ?)",
                            (str(latest_acct_ver),),
                        )
                        cur.execute(
                            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_last_synced_at', ?)",
                            (now_sync,),
                        )
                        ledger.conn.commit()
                except Exception:
                    ledger.conn.rollback()
                    raise

            snapshot = None
            if applied_count > 0 and not needs_full_snapshot:
                snapshot = _refresh_mobile_config_and_snapshot_after_sync(
                    ledger, config_meta=payload.get("config_meta")
                )
            return json.dumps(
                {
                    "success": True,
                    "needs_full_snapshot": needs_full_snapshot,
                    "applied_count": applied_count,
                    "last_synced_seq": last_seq,
                    "account_version": latest_acct_ver,
                    "ledger_epoch": local_epoch,
                    "has_more": has_more,
                    "snapshot": snapshot,
                },
                ensure_ascii=False,
            )
        finally:
            ledger.close()
    except Exception as exc:
        log.exception("apply_desktop_sync_events_local failed: %s", exc)
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)


def update_sync_device_role_local(role: str) -> str:
    """Persist server-assigned device role ('mobile_readonly' or 'mobile_sync')."""
    _require_init()
    role_clean = str(role or "mobile_readonly").strip().lower()
    if role_clean not in {"mobile_readonly", "mobile_sync", "mobile_rw"}:
        role_clean = "mobile_readonly"
    ledger = _open_ledger()
    try:
        with ledger._lock:
            with ledger.conn:
                ledger.conn.execute(
                    "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('desktop_device_role', ?)",
                    (role_clean,),
                )
        return json.dumps({"success": True, "device_role": role_clean}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def get_pending_outbox_local() -> str:
    """Return queued/conflicted mobile outbox operations ordered by device_seq."""
    _require_init()
    ledger = _open_ledger()
    try:
        with ledger._lock:
            kv = _read_sync_kv(ledger.conn)
            rows = ledger.conn.execute(
                """SELECT * FROM mobile_outbox
                   WHERE status IN ('PENDING', 'SENDING', 'CONFLICT', 'INVALID')
                   ORDER BY device_seq ASC"""
            ).fetchall()
        items = []
        pending_count = 0
        conflict_count = 0
        invalid_count = 0
        for r in rows:
            st = str(r["status"] or "PENDING")
            if st in {"PENDING", "SENDING"}:
                pending_count += 1
            elif st == "CONFLICT":
                conflict_count += 1
            else:
                invalid_count += 1
            try:
                p_obj = json.loads(r["payload_json"] or "{}")
            except Exception:
                p_obj = {}
            items.append(
                {
                    "op_id": str(r["op_id"]),
                    "device_seq": int(r["device_seq"]),
                    "op_type": str(r["op_type"]),
                    "base_account_version": int(r["base_account_version"]),
                    "server_id": str(r["server_id"] or ""),
                    "ledger_epoch": str(r["ledger_epoch"] or ""),
                    "payload": p_obj,
                    "status": st,
                    "error_code": str(r["error_code"] or ""),
                    "error_message": str(r["error_message"] or ""),
                    "retry_count": int(r["retry_count"] or 0),
                    "created_at": str(r["created_at"] or ""),
                    "updated_at": str(r["updated_at"] or ""),
                }
            )
        return json.dumps(
            {
                "success": True,
                "ledger_epoch": kv.get("desktop_ledger_epoch", ""),
                "device_role": kv.get("desktop_device_role", "mobile_readonly"),
                "pending_count": pending_count,
                "conflict_count": conflict_count,
                "invalid_count": invalid_count,
                "items": items,
            },
            ensure_ascii=False,
        )
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def mark_outbox_push_results_local(
    push_response_json: str,
    expected_server_id: str = "",
    expected_ledger_epoch: str = "",
) -> str:
    """Update mobile_outbox rows from desktop /api/sync/push batch response atomically."""
    _require_init()
    try:
        resp = json.loads(push_response_json)
        if not isinstance(resp, dict):
            raise ValueError("无效的 /api/sync/push 返回载荷")
        results = list(resp.get("results") or [])
        now_str = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
        ledger = _open_ledger()
        try:
            acked = 0
            conflicts = 0
            invalid = 0
            with ledger._lock:
                ledger.conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = ledger.conn.cursor()
                    kv = _read_sync_kv(ledger.conn)
                    local_sid = kv.get("desktop_server_id", "").strip()
                    local_ep = kv.get("desktop_ledger_epoch", "").strip()
                    exp_sid = str(expected_server_id or "").strip()
                    exp_ep = str(expected_ledger_epoch or "").strip()
                    body_sid = str(resp.get("server_id") or "").strip()
                    body_ep = str(resp.get("ledger_epoch") or "").strip()
                    if (
                        not local_sid
                        or not local_ep
                        or (exp_sid and exp_sid != local_sid)
                        or (exp_ep and exp_ep != local_ep)
                        or (body_sid and body_sid != local_sid)
                        or (body_ep and body_ep != local_ep)
                    ):
                        ledger.conn.rollback()
                        return json.dumps(
                            {
                                "success": False,
                                "error": "推送结果来源与当前桌面账本身份/世代不匹配，已拒绝更新本地队列",
                            },
                            ensure_ascii=False,
                        )
                    for item in results:
                        op_id = str(item.get("op_id") or "").strip()
                        if not op_id:
                            continue
                        st = str(item.get("status") or "").upper()
                        err_code = str(item.get("error_code") or "")
                        err_msg = str(item.get("message") or "")
                        srv_seq = item.get("server_seq")
                        srv_tid = item.get("server_trade_id")
                        if st in {"APPLIED", "ALREADY_APPLIED"}:
                            upd = cur.execute(
                                """UPDATE mobile_outbox
                                   SET status = 'ACKED',
                                       server_seq = COALESCE(?, server_seq),
                                       server_trade_id = COALESCE(?, server_trade_id),
                                       error_code = '',
                                       error_message = '',
                                       updated_at = ?
                                   WHERE op_id = ?
                                     AND server_id = ?
                                     AND ledger_epoch = ?
                                     AND status IN ('PENDING', 'SENDING')""",
                                (srv_seq, srv_tid, now_str, op_id, local_sid, local_ep),
                            )
                            acked += upd.rowcount
                        elif st == "CONFLICT":
                            upd = cur.execute(
                                """UPDATE mobile_outbox
                                   SET status = 'CONFLICT',
                                       error_code = ?,
                                       error_message = ?,
                                       retry_count = COALESCE(retry_count, 0) + 1,
                                       updated_at = ?
                                   WHERE op_id = ?
                                     AND server_id = ?
                                     AND ledger_epoch = ?
                                     AND status IN ('PENDING', 'SENDING')""",
                                (err_code, err_msg, now_str, op_id, local_sid, local_ep),
                            )
                            conflicts += upd.rowcount
                        else:
                            upd = cur.execute(
                                """UPDATE mobile_outbox
                                   SET status = 'INVALID',
                                       error_code = ?,
                                       error_message = ?,
                                       retry_count = COALESCE(retry_count, 0) + 1,
                                       updated_at = ?
                                   WHERE op_id = ?
                                     AND server_id = ?
                                     AND ledger_epoch = ?
                                     AND status IN ('PENDING', 'SENDING')""",
                                (err_code, err_msg, now_str, op_id, local_sid, local_ep),
                            )
                            invalid += upd.rowcount
                    ledger.conn.commit()
                except Exception:
                    ledger.conn.rollback()
                    raise
            return json.dumps(
                {
                    "success": True,
                    "acked": acked,
                    "conflicts": conflicts,
                    "invalid": invalid,
                },
                ensure_ascii=False,
            )
        finally:
            ledger.close()
    except Exception as exc:
        log.exception("mark_outbox_push_results_local failed: %s", exc)
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)


def dismiss_outbox_op_local(op_id: str) -> str:
    """Remove an abandoned/resolved CONFLICT or INVALID operation from mobile_outbox."""
    _require_init()
    op_clean = str(op_id or "").strip()
    if not op_clean:
        return json.dumps({"success": False, "error": "op_id 不能为空"}, ensure_ascii=False)
    ledger = _open_ledger()
    try:
        with ledger._lock:
            with ledger.conn:
                cur = ledger.conn.execute("DELETE FROM mobile_outbox WHERE op_id = ?", (op_clean,))
        return json.dumps({"success": True, "deleted": cur.rowcount == 1}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()


def retry_outbox_op_local(op_id: str) -> str:
    """Re-arm a CONFLICT/INVALID operation to PENDING against the currently paired writable desktop ledger."""
    _require_init()
    op_clean = str(op_id or "").strip()
    if not op_clean:
        return json.dumps({"success": False, "requeued": False, "error": "op_id 不能为空"}, ensure_ascii=False)
    now_str = datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")
    ledger = _open_ledger()
    try:
        with ledger._lock:
            with ledger.conn:
                kv = _read_sync_kv(ledger.conn)
                cur_sid = kv.get("desktop_server_id", "").strip()
                cur_ep = kv.get("desktop_ledger_epoch", "").strip()
                cur_role = kv.get("desktop_device_role", "mobile_readonly").strip()
                if not cur_sid or not cur_ep:
                    return json.dumps(
                        {"success": False, "requeued": False, "error": "当前未配对桌面账本，禁止重放离线操作"},
                        ensure_ascii=False,
                    )
                if cur_role not in {"mobile_sync", "mobile_rw"}:
                    return json.dumps(
                        {"success": False, "requeued": False, "error": "当前设备为只读镜像，无法重放写入操作"},
                        ensure_ascii=False,
                    )
                row = ledger.conn.execute(
                    "SELECT server_id, status FROM mobile_outbox WHERE op_id = ?",
                    (op_clean,),
                ).fetchone()
                if row is None:
                    return json.dumps(
                        {"success": False, "requeued": False, "error": "未找到对应的离线操作"},
                        ensure_ascii=False,
                    )
                orig_sid = str(row["server_id"] or "").strip()
                if not orig_sid or orig_sid != cur_sid:
                    return json.dumps(
                        {"success": False, "requeued": False, "error": "该操作缺少来源或属于另一台桌面端，禁止跨服务器重放"},
                        ensure_ascii=False,
                    )
                cur_ver = int(kv.get("desktop_account_version") or 1)
                cur = ledger.conn.execute(
                    """UPDATE mobile_outbox
                       SET status = 'PENDING',
                           base_account_version = ?,
                           server_id = ?,
                           ledger_epoch = ?,
                           error_code = '',
                           error_message = '',
                           updated_at = ?
                       WHERE op_id = ? AND status IN ('CONFLICT', 'INVALID', 'PENDING')""",
                    (cur_ver, cur_sid, cur_ep, now_str, op_clean),
                )
        return json.dumps({"success": True, "requeued": cur.rowcount == 1}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"success": False, "requeued": False, "error": str(exc)}, ensure_ascii=False)
    finally:
        ledger.close()
