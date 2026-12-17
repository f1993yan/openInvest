"""Long-only portfolio allocation with explicit cash and turnover costs.

Hautsch and Voigt (2019), doi:10.1016/j.jeconom.2019.04.028.
This applies their L1/L2 turnover regularization to the existing A-share alpha;
it does not reproduce their forecasting model. Parameters were frozen using
the pre-evaluation sample, not claimed to be universally optimal.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

MODEL_KEY = "ashare_transaction_cost_regularized_v1"
ROUTE_B_MODEL_KEY = "ashare_e30_cv_iv_v1"
ACTIVE_MODEL_KEYS = frozenset({MODEL_KEY, ROUTE_B_MODEL_KEY})
NTZ_HALF_WIDTH = 0.02  # 2% economic no-trade half-band around anchor a -> kappa = c / delta = 0.09


@dataclass(frozen=True)
class AllocationParameters:
    risk_aversion: float = 2.0
    l2_turnover: float = 0.02
    covariance_sessions: int = 126
    diagonal_shrinkage: float = 0.20
    horizon_sessions: int = 5
    alpha_horizon_sessions: int = 20
    fee_rate: float = 0.0013
    slippage_rate: float = 0.0005
    minimum_fee_cny: float = 5.0
    max_name_weight: float = 0.35
    max_gross_weight: float = 0.95


PARAMETERS = AllocationParameters()


def portfolio_decision_as_optimizer(decision: dict, *, price: float, factor: Any = None):
    """Keep the existing response/synthesis contract without a second optimizer."""
    from core.decision_optimizer import OptimizedDecision

    return OptimizedDecision(
        verdict=str(decision.get("verdict") or "WAIT"),
        alloc_cny=float(decision.get("alloc_cny", 0)), confidence=0.5,
        lots=int(float(decision.get("units", 0))//100), hand_cost=price*100,
        edge_cny=0, expected_return_pct=float(getattr(factor, "expected_return_pct", 0)),
        sigma_30d_pct=0, p_directional=0.5, odds=0, kelly_fraction=0,
        target_position_pct=float(decision.get("target_weight_pct", 0)), cvar_95_loss_pct=0,
        reason=str(decision.get("reason") or "portfolio_plan_unavailable"),
        behavioral_factor_score=float(getattr(factor, "score", 0)),
        behavioral_target_weight_pct=float(decision.get("target_weight_pct", 0)),
        behavioral_selected=bool(decision.get("selected", False)),
        behavioral_low_confidence=bool(getattr(factor, "low_confidence", True)),
        behavioral_model=str(getattr(factor, "model_key", "none")),
        behavioral_optimizer_weight=0,
        behavioral_trailing_3m_return_pct=float(getattr(factor, "trailing_3m_factor_return_pct", 0)),
        behavioral_trailing_3m_hit_rate=float(getattr(factor, "trailing_3m_hit_rate", 0.5)),
        behavioral_trailing_3m_sample_size=int(getattr(factor, "trailing_3m_sample_size", 0)))


def historical_covariance(
    histories: Mapping[str, pd.DataFrame], symbols: list[str], *, as_of: str,
    parameters: AllocationParameters = PARAMETERS,
) -> np.ndarray:
    """Use completed bars only; require aligned, sufficient observations."""
    closes = {}
    for symbol in symbols:
        frame = histories[symbol].copy()
        frame.index = pd.to_datetime(frame.index).tz_localize(None)
        frame = frame.loc[frame.index <= pd.Timestamp(as_of)].sort_index()
        frame = frame[~frame.index.duplicated(keep="last")]
        if "Close" not in frame or len(frame) < parameters.covariance_sessions+1:
            raise ValueError("insufficient_covariance_history")
        close = pd.to_numeric(frame.Close, errors="coerce")
        if close.isna().any() or (close <= 0).any():
            raise ValueError("invalid_covariance_prices")
        closes[symbol] = close
    prices = pd.DataFrame(closes).ffill()
    returns = prices.pct_change(fill_method=None).dropna().tail(parameters.covariance_sessions)
    if len(returns) < parameters.covariance_sessions:
        raise ValueError("insufficient_aligned_covariance_history")
    covariance = returns.cov().to_numpy() * parameters.horizon_sessions
    rho = parameters.diagonal_shrinkage
    covariance = (1-rho)*covariance + rho*np.diag(np.diag(covariance))
    covariance += np.eye(len(symbols))*1e-8
    if not np.isfinite(covariance).all():
        raise ValueError("nonfinite_covariance")
    return covariance


def optimize_transaction_cost_portfolio(
    *, symbols: list[str], current_weights: Mapping[str, float],
    selected: set[str], expected_returns_pct: Mapping[str, float],
    covariance: np.ndarray, budget_fraction: float = 1.0,
    fixed_weight: float = 0.0, cash_reserve: float = 0.05,
    parameters: AllocationParameters = PARAMETERS,
) -> dict[str, Any]:
    """Solve the same one-period L1+L2 objective as the isolated research."""
    import cvxpy as cp

    n = len(symbols)
    if not n or budget_fraction <= 0:
        return {"model": MODEL_KEY, "weights": {s: 0.0 for s in symbols},
                "status": "cash", "parameters": asdict(parameters)}
    current = np.array([current_weights.get(s, 0.0) for s in symbols], dtype=float)
    upper = np.array([parameters.max_name_weight if s in selected else 0.0 for s in symbols])
    mu = np.array([np.clip(expected_returns_pct.get(s, 0.0), -15, 15)/100
                   * parameters.horizon_sessions/parameters.alpha_horizon_sessions for s in symbols])
    if covariance.shape != (n, n) or not all(np.isfinite(a).all() for a in [current, covariance, mu]):
        raise ValueError("invalid_portfolio_inputs")
    if (current < 0).any() or not 0 < budget_fraction <= 1.000001:
        raise ValueError("invalid_portfolio_budget")
    w, cash, cost = cp.Variable(n), cp.Variable(), cp.Variable(nonneg=True)
    cost_rate = parameters.fee_rate+parameters.slippage_rate
    # Foreign positions are fixed. Reserve all attainable cash when they leave
    # less than the requested reserve, including the cost of liquidating A shares.
    # Requiring B*(1-cost) in that case would make even a full exit infeasible.
    exit_cost = cost_rate*float(current.sum())
    attainable_cash = max(0, (budget_fraction-exit_cost)/max(1-exit_cost, 1e-12))
    floor = min(max(cash_reserve, 0), attainable_cash)
    constraints = [w >= 0, w <= cp.multiply(upper, 1-cost),
                   cp.sum(w)+cash == budget_fraction-cost,
                   cash >= floor*(1-cost),
                   cp.sum(w) <= max(0, parameters.max_gross_weight-fixed_weight)*(1-cost),
                   cost >= cost_rate*cp.norm1(w-current)]
    objective = (mu@w - parameters.risk_aversion/2*cp.quad_form(w, cp.psd_wrap(covariance))
                 - cost - parameters.l2_turnover/2*cp.sum_squares(w-current))
    problem = cp.Problem(cp.Maximize(objective), constraints)
    problem.solve(solver="CLARABEL", max_iter=300, tol_feas=1e-9)
    if problem.status not in {cp.OPTIMAL, cp.OPTIMAL_INACCURATE} or w.value is None:
        raise RuntimeError("portfolio_solver_unavailable")
    violation = max(float(np.max(np.abs(c.violation()))) for c in constraints)
    if violation > 1e-6:
        raise RuntimeError("portfolio_solver_infeasible_residual")
    weights = np.clip(np.asarray(w.value).flatten(), 0, upper)
    weights[upper == 0] = 0.0
    return {"model": MODEL_KEY, "weights": dict(zip(symbols, weights.tolist())),
            "cash_weight": float(cash.value), "estimated_cost_weight": float(cost.value),
            "cash_reserve_weight_floor": floor,
            "objective": float(problem.value), "status": problem.status,
            "max_constraint_violation": violation, "parameters": asdict(parameters)}


def is_star_market(symbol: str) -> bool:
    """Return True for SSE STAR Market symbols (688*/689*)."""
    return str(symbol or "").strip().upper().startswith(("688", "689"))


def enforce_ashare_order_qty(symbol: str, side: int, qty: int, held: float) -> int:
    """Enforce A-share board-lot and STAR Market (688*/689*) 200-share auction rules.

    - BUY / ACCUMULATE (side > 0): 100-share board-lot floored; STAR requires >= 200 shares
      for both initial entries and subsequent adds.
    - SELL / TRIM (side < 0): capped at ``held``; partial trims floor to 100-share lots;
      STAR requires >= 200 shares unless liquidating a < 200-share odd-lot balance in full.
    """
    side_i = int(side)
    if side_i == 0 or not math.isfinite(float(held)):
        return 0
    q = max(0, int(qty))
    held_int = max(0, int(math.floor(float(held) + 1e-6)))
    star = is_star_market(symbol)

    if side_i > 0:
        q = (q // 100) * 100
        return 0 if (star and q < 200) else q

    if held_int <= 0 or q <= 0:
        return 0
    q = min(q, held_int)
    if star:
        if held_int < 200:
            return held_int if q == held_int else 0
        if q < held_int and q % 100 != 0:
            q = (q // 100) * 100
        return q if q >= 200 else 0
    if q < held_int and q % 100 != 0:
        q = (q // 100) * 100
    return q


def normalize_hk_session_date(dt: Any) -> pd.Timestamp:
    """Normalize any date/datetime (naive, +08:00, or UTC) to tz-naive Asia/Shanghai midnight."""
    ts = pd.Timestamp(dt)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)
    return ts.normalize()


def _normalize_hk_series(hk_series: pd.Series) -> tuple[pd.DatetimeIndex, np.ndarray]:
    """Sort by full timestamp first, then normalize to unique Asia/Shanghai trading dates."""
    if hk_series is None or len(hk_series) == 0:
        return pd.DatetimeIndex([]), np.array([], dtype=float)
    idx = pd.DatetimeIndex(hk_series.index)
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Shanghai").tz_localize(None)
    vals = pd.to_numeric(hk_series, errors="coerce").to_numpy(dtype=float)
    valid = np.isfinite(vals) & (vals > 0.0)
    if not valid.all():
        idx = idx[valid]
        vals = vals[valid]
    if len(idx) == 0:
        return idx, vals
    if not idx.is_monotonic_increasing:
        order = np.argsort(idx.asi8, kind="mergesort")
        idx = idx[order]
        vals = vals[order]
    idx_norm = idx.normalize()
    if idx_norm.has_duplicates:
        keep = ~idx_norm.duplicated(keep="last")
        idx_norm = idx_norm[keep]
        vals = vals[keep]
    return idx_norm, vals


def strict_prior_hk_close(hk_series: pd.Series, dt: Any) -> float:
    """Return latest valid HK close strictly before session date ``dt`` (< dt)."""
    dt_day = normalize_hk_session_date(dt)
    idx, vals = _normalize_hk_series(hk_series)
    pos = int(idx.searchsorted(dt_day, side="left")) - 1
    if pos < 0 or idx[pos] >= dt_day:
        raise ValueError(f"no_prior_hk_bar_before_{dt_day.date()}")
    return float(vals[pos])


def compute_cv_exposure_cap(
    histories: Mapping[str, pd.DataFrame],
    selected: Sequence[str] | set[str],
    *,
    as_of: str,
    gross_cap: float = PARAMETERS.max_gross_weight,
) -> dict[str, Any]:
    """Weekly 252-day basket CV volatility scaling (20d >= p80 -> scale by sigma252/sigma20)."""
    symbols = sorted({str(s).strip().upper() for s in selected})
    if not symbols:
        return {"limit": float(gross_cap), "cash_reserve_floor": 0.05, "triggered": False, "fallback": True}
    closes: dict[str, pd.Series] = {}
    cutoff = pd.Timestamp(as_of)
    for symbol in symbols:
        frame = histories.get(symbol)
        if frame is None or frame.empty or "Close" not in frame:
            return {"limit": float(gross_cap), "cash_reserve_floor": 0.05, "triggered": False, "fallback": True}
        f = frame.copy()
        f.index = pd.to_datetime(f.index, errors="coerce").tz_localize(None)
        f = f.loc[f.index <= cutoff].sort_index()
        f = f[~f.index.duplicated(keep="last")]
        close = pd.to_numeric(f["Close"], errors="coerce")
        if close.isna().any() or (close <= 0).any():
            return {"limit": float(gross_cap), "cash_reserve_floor": 0.05, "triggered": False, "fallback": True}
        closes[symbol] = close
    prices = pd.DataFrame(closes).ffill()
    rets = prices.pct_change(fill_method=None).dropna(how="all").tail(252)
    if len(rets) < 252:
        return {"limit": float(gross_cap), "cash_reserve_floor": 0.05, "triggered": False, "fallback": True}
    arr = rets.to_numpy(dtype=float)
    ok = np.isfinite(arr)
    counts = ok.sum(axis=1)
    if (counts <= 0).any():
        return {"limit": float(gross_cap), "cash_reserve_floor": 0.05, "triggered": False, "fallback": True}
    x = np.where(ok, arr, 0.0).sum(axis=1) / counts
    sigma252 = float(x.std(ddof=1))
    sigma20 = float(x[-20:].std(ddof=1))
    cs = np.r_[0.0, x.cumsum()]
    cs2 = np.r_[0.0, (x * x).cumsum()]
    vol20_series = np.sqrt(np.maximum(0.0, (cs2[20:] - cs2[:-20] - (cs[20:] - cs[:-20]) ** 2 / 20.0) / 19.0))
    p80 = float(np.quantile(vol20_series, 0.8))
    ratio = min(1.0, sigma252 / max(1e-12, sigma20))
    triggered = sigma20 >= p80
    limit = float(gross_cap) * (ratio if triggered else 1.0)
    limit = max(0.0, min(float(gross_cap), limit))
    cash_floor = 0.05 if limit >= float(gross_cap) - 1e-12 else max(0.05, 1.0 - limit)
    return {
        "limit": limit,
        "cash_reserve_floor": cash_floor,
        "triggered": bool(triggered),
        "fallback": False,
        "sigma20": sigma20,
        "sigma252": sigma252,
        "p80": p80,
        "as_of": as_of,
    }


def _cap_redistribute(priority: np.ndarray, cap: float, gross: float) -> np.ndarray:
    if gross <= 1e-12 or not len(priority):
        return np.zeros(len(priority), dtype=float)
    free = np.ones(len(priority), dtype=bool)
    target = np.zeros(len(priority), dtype=float)
    for _ in range(len(priority)):
        ix = np.flatnonzero(free)
        if not len(ix):
            break
        rem = gross - float(target.sum())
        if rem <= 1e-12:
            break
        part = priority[ix] / priority[ix].sum() * rem
        if part.max() <= cap + 1e-12:
            target[ix] = np.minimum(part, cap)
            break
        excess = ix[part > cap]
        target[excess] = cap
        free[excess] = False
    return target


def optimize_iv_ntz_portfolio(
    *,
    symbols: list[str],
    current_weights: Mapping[str, float],
    selected: set[str],
    covariance: np.ndarray,
    budget_fraction: float = 1.0,
    fixed_weight: float = 0.0,
    cash_reserve: float = 0.05,
    parameters: AllocationParameters = PARAMETERS,
) -> dict[str, Any]:
    """Route B allocator: Boyd L1 No-Trade-Zone inverse-volatility tracking."""
    import cvxpy as cp

    n = len(symbols)
    if not n or not selected or budget_fraction <= 0:
        return {
            "model": ROUTE_B_MODEL_KEY,
            "weights": {s: 0.0 for s in symbols},
            "cash_weight": max(0.0, float(budget_fraction)),
            "estimated_cost_weight": 0.0,
            "cash_reserve_weight_floor": float(cash_reserve),
            "status": "cash",
            "parameters": asdict(parameters),
        }

    current = np.array([current_weights.get(s, 0.0) for s in symbols], dtype=float)
    if covariance.shape != (n, n) or not all(np.isfinite(a).all() for a in (current, covariance)):
        raise ValueError("invalid_portfolio_inputs")
    if (current < 0).any() or not 0 < budget_fraction <= 1.000001:
        raise ValueError("invalid_portfolio_budget")

    ix = [j for j, s in enumerate(symbols) if s in selected]
    if not ix:
        return {
            "model": ROUTE_B_MODEL_KEY,
            "weights": {s: 0.0 for s in symbols},
            "cash_weight": max(0.0, float(budget_fraction)),
            "estimated_cost_weight": 0.0,
            "cash_reserve_weight_floor": float(cash_reserve),
            "status": "cash",
            "parameters": asdict(parameters),
        }

    cost_rate = float(parameters.fee_rate + parameters.slippage_rate)
    exit_cost = cost_rate * float(current.sum())
    attainable_cash = max(0.0, (budget_fraction - exit_cost) / max(1.0 - exit_cost, 1e-12))
    floor = min(max(float(cash_reserve), 0.0), attainable_cash)
    gross_cap = max(0.0, float(parameters.max_gross_weight) - float(fixed_weight))
    target_gross = max(0.0, min(gross_cap, budget_fraction - floor))

    diag_sub = np.maximum(np.diag(covariance[np.ix_(ix, ix)]), 1e-10)
    priority = 1.0 / np.sqrt(diag_sub)
    anchor = np.zeros(n, dtype=float)
    anchor[ix] = _cap_redistribute(priority, cap=float(parameters.max_name_weight), gross=target_gross)

    upper = np.array([parameters.max_name_weight if s in selected else 0.0 for s in symbols], dtype=float)
    w, cash, cost = cp.Variable(n), cp.Variable(), cp.Variable(nonneg=True)
    constraints = [
        w >= 0,
        w <= cp.multiply(upper, 1.0 - cost),
        cp.sum(w) + cash == budget_fraction - cost,
        cash >= floor * (1.0 - cost),
        cp.sum(w) <= gross_cap * (1.0 - cost),
        cost >= cost_rate * cp.norm1(w - current),
    ]
    kappa = cost_rate / NTZ_HALF_WIDTH
    h_mat = float(parameters.risk_aversion) * covariance + kappa * np.eye(n)
    loss = 0.5 * cp.quad_form(w - anchor, cp.psd_wrap(h_mat)) + cost
    problem = cp.Problem(cp.Minimize(loss), constraints)
    problem.solve(solver="CLARABEL", max_iter=300, tol_feas=1e-9)
    if problem.status not in {cp.OPTIMAL, cp.OPTIMAL_INACCURATE} or w.value is None:
        raise RuntimeError("portfolio_solver_unavailable")
    violation = max(float(np.max(np.abs(c.violation()))) for c in constraints)
    if violation > 1e-6:
        raise RuntimeError("portfolio_solver_infeasible_residual")
    weights = np.clip(np.asarray(w.value).flatten(), 0.0, upper)
    weights[upper == 0] = 0.0
    return {
        "model": ROUTE_B_MODEL_KEY,
        "weights": dict(zip(symbols, weights.tolist())),
        "anchor": dict(zip(symbols, anchor.tolist())),
        "cash_weight": float(cash.value),
        "estimated_cost_weight": float(cost.value),
        "cash_reserve_weight_floor": float(floor),
        "objective": -float(problem.value),
        "status": problem.status,
        "max_constraint_violation": violation,
        "parameters": asdict(parameters),
    }
