"""Isolated 4-week P7 shadow execution, live comparison, and popup alert service.

When production defaults to Route B (``ashare_e30_cv_iv_v1``), this module keeps
original ``P7`` (``a_share_behavioral_v1`` + ``ashare_transaction_cost_regularized_v1``
+ ``fixed_top7_v1``) running in an isolated paper portfolio for 4 complete weekly
rebalance cycles. After 4 cycles complete, it compares realized live vs shadow
returns, drawdowns, and operational diffs, writes a markdown/JSON audit report,
and pops up a Windows alert via ``send_windows_toast`` if Route B underperforms
expectation.

This tracker never mutates ``db/accounts.db`` or live allocation/factor state.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
from datetime import datetime, time
import json
import logging
import math
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from core.ashare_behavioral_factor import LEGACY_MODEL_KEY
from core.right_side_trend_gate import evaluate_right_side_trend_gate
from core.transaction_cost_portfolio import (
    MODEL_KEY, PARAMETERS, ROUTE_B_MODEL_KEY, enforce_ashare_order_qty,
)
from jobs.market_monitor_alerts import select_portfolio_plan_alerts
from jobs.market_monitor_quotes import build_behavioral_factor_context
from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode
from services.ashare_allocation import (
    _clock, _local, active_model_key, is_ashare, plan_decision, prepare_account_plan, shadow_model_key,
)
from utils.market_data_provider import quote_is_stale
from utils.safe_persistence import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Asia/Shanghai")
log = logging.getLogger(__name__)

SHADOW_P7_ALLOC_STATE_PATH = ROOT / "data" / "shadow_p7_allocation_state.json"
SHADOW_P7_FACTOR_STATE_PATH = ROOT / "data" / "shadow_p7_behavioral_factor_state.json"
SHADOW_P7_TRACKER_PATH = ROOT / "data" / "shadow_p7_ab_tracker.json"
REPORT_MD_PATH = ROOT / "data" / "route_b_vs_p7_4week_report.md"
REPORT_JSON_PATH = ROOT / "data" / "route_b_vs_p7_4week_report.json"
MIN_SESSIONS_PER_FULL_WEEK = 3


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def _iso_week_label(session_date: str) -> str:
    iso = datetime.fromisoformat(session_date).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _valuation_session(moment: datetime) -> str:
    import exchange_calendars as xcal
    calendar = xcal.get_calendar("XSHG")
    s = calendar.date_to_session(moment.date().isoformat(), direction="previous")
    return str(s.date())


def _t2_settle_date(session_date: str) -> str:
    try:
        from db.account_ledger import _settlement_date
        return _settlement_date(session_date, sessions=2, calendar_code="XHKG")
    except Exception:
        return session_date


def invalidate_shadow_tracker_if_model_changed(
    *,
    primary_model: str,
    shadow_model: Optional[str],
    tracker_path: Path = SHADOW_P7_TRACKER_PATH,
    now: Optional[datetime] = None,
) -> bool:
    if os.getenv("PYTEST_CURRENT_TEST") and tracker_path == SHADOW_P7_TRACKER_PATH:
        tracker_path = Path(tempfile.gettempdir()) / "openinvest_pytest_shadow_p7" / tracker_path.name
    if not tracker_path.exists():
        return False
    try:
        state = json.loads(tracker_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(state, dict) or not state.get("initialized") or state.get("invalidated_reason"):
        return False
    expected_primary = state.get("primary_model") or ROUTE_B_MODEL_KEY
    expected_shadow = state.get("shadow_model") or MODEL_KEY
    if (not shadow_model or primary_model == shadow_model
            or primary_model != expected_primary or shadow_model != expected_shadow):
        state["invalidated_reason"] = "model_binding_changed"
        state["invalidated_at"] = _local(now).isoformat(timespec="seconds")
        atomic_write_json(tracker_path, state)
        return True
    return False


def load_shadow_holding_symbols(tracker_path: Path = SHADOW_P7_TRACKER_PATH) -> List[str]:
    if os.getenv("PYTEST_CURRENT_TEST") and tracker_path == SHADOW_P7_TRACKER_PATH:
        tracker_path = Path(tempfile.gettempdir()) / "openinvest_pytest_shadow_p7" / tracker_path.name
    if not tracker_path.exists():
        return []
    try:
        state = json.loads(tracker_path.read_text(encoding="utf-8"))
        return sorted({
            str(h.get("symbol") or "").upper()
            for h in (state.get("shadow_holdings") or [])
            if isinstance(h, dict) and h.get("symbol") and _safe_float(h.get("units")) > 0
        })
    except Exception:
        return []


def _count_completed_cycles(
    active_weeks: List[str],
    week_sessions: Dict[str, List[str]],
    moment: datetime,
    *,
    min_sessions: int = MIN_SESSIONS_PER_FULL_WEEK,
) -> int:
    if not active_weeks:
        return 0
    latest_week = active_weeks[-1]
    friday_close_done = moment.weekday() == 4 and moment.time() >= time(14, 55)
    completed = 0
    for week in active_weeks:
        if len(week_sessions.get(week) or []) < min_sessions:
            continue
        if week != latest_week or friday_close_done:
            completed += 1
    return completed


def _fresh_price(info: Optional[Dict[str, Any]], moment: Optional[datetime] = None) -> float:
    if not isinstance(info, dict):
        return 0.0
    if quote_is_stale(info, now=moment, require_timestamp=False):
        return 0.0
    px = _safe_float(info.get("price"))
    return px if px > 0 else 0.0


def _portfolio_equity_with_status(
    holdings: List[Dict[str, Any]],
    cash: float,
    pending_cash: float,
    prices: Dict[str, Dict[str, Any]],
    last_known_prices: Optional[Dict[str, float]] = None,
    *,
    now: Optional[datetime] = None,
) -> Tuple[float, List[str]]:
    total = max(0.0, _safe_float(cash)) + max(0.0, _safe_float(pending_cash))
    missing_symbols: List[str] = []
    for h in holdings:
        units = _safe_float(h.get("units"))
        if units <= 0:
            continue
        sym = str(h.get("symbol") or "").upper()
        px = _fresh_price(prices.get(sym), moment=now)
        if px <= 0:
            missing_symbols.append(sym)
            last_px = _safe_float((last_known_prices or {}).get(sym))
            px = last_px if last_px > 0 else _safe_float(h.get("avg_cost") or h.get("cost_basis") or h.get("cost"))
        total += units * px
    return total, sorted(set(missing_symbols))


def _portfolio_equity(
    holdings: List[Dict[str, Any]],
    cash: float,
    pending_cash: float,
    prices: Dict[str, Dict[str, Any]],
    last_known_prices: Optional[Dict[str, float]] = None,
    *,
    now: Optional[datetime] = None,
) -> float:
    total, _ = _portfolio_equity_with_status(
        holdings, cash, pending_cash, prices, last_known_prices=last_known_prices, now=now,
    )
    return total


def _metrics_from_history(df: Any, current_price: float = 0.0) -> Optional[Dict[str, Any]]:
    if df is None or getattr(df, "empty", True):
        return None
    cols = {str(c).lower(): c for c in getattr(df, "columns", [])}
    close_col = cols.get("close")
    if close_col is None:
        return None
    close = df[close_col].dropna().astype(float)
    if len(close) < 20:
        return None
    px = current_price if current_price > 0 else float(close.iloc[-1])
    ma20 = float(close.tail(20).mean())
    ma120 = float(close.tail(120).mean()) if len(close) >= 120 else float(close.mean())
    ref_px = float(close.iloc[-31]) if len(close) >= 31 else float(close.iloc[0])
    ret30 = (float(close.iloc[-1]) / ref_px - 1.0) if ref_px > 0 else 0.0
    delta = close.diff()
    gain = float(delta.clip(lower=0.0).tail(14).mean() or 0.0)
    loss = float((-delta.clip(upper=0.0)).tail(14).mean() or 0.0)
    if loss > 0:
        rsi14 = 100.0 - 100.0 / (1.0 + gain / loss)
    elif gain > 0:
        rsi14 = 100.0
    else:
        rsi14 = 50.0
    rvol = 1.0
    vol_col = cols.get("volume")
    if vol_col is not None:
        vol = df[vol_col].dropna().astype(float)
        if len(vol) >= 20:
            vmean = float(vol.tail(20).mean() or 0.0)
            if vmean > 0:
                rvol = float(vol.iloc[-1]) / vmean
    atr_pct = 2.0
    high_col = cols.get("high")
    low_col = cols.get("low")
    if high_col is not None and low_col is not None:
        high = df[high_col].astype(float)
        low = df[low_col].astype(float)
        atr_val = float(((high - low) / close.replace(0.0, float("nan")) * 100.0).dropna().tail(14).mean() or 0.0)
        if atr_val > 0:
            atr_pct = atr_val
    else:
        ret_std = float(close.pct_change().abs().dropna().tail(14).mean() or 0.0) * 100.0
        if ret_std > 0:
            atr_pct = ret_std
    return {
        "ma20": ma20,
        "ma120": ma120,
        "current_price": px,
        "return_30d": ret30,
        "rsi14": rsi14,
        "rvol": rvol,
        "atr_pct": atr_pct,
    }


def _normalize_holdings(holdings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized = []
    for h in holdings:
        units = _safe_float(h.get("units"))
        if units <= 0:
            continue
        normalized.append({
            "symbol": str(h.get("symbol") or "").upper(),
            "name": str(h.get("name") or h.get("symbol") or ""),
            "market": str(h.get("market") or "a").lower(),
            "units": float(units),
            "cost_basis": _safe_float(h.get("cost_basis") or h.get("avg_cost") or h.get("cost")),
        })
    return normalized


def _normalize_trades(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for idx, t in enumerate(trades, 1):
        out.append({
            "id": int(t.get("id") or idx),
            "symbol": str(t.get("symbol") or "").upper(),
            "direction": str(t.get("direction") or "").upper(),
            "units": _safe_float(t.get("units")),
            "trade_date": str(t.get("trade_date") or "")[:10],
            "price": _safe_float(t.get("price")),
            "fee": _safe_float(t.get("fee")),
            "source": str(t.get("source") or "initial_sync"),
        })
    return out


def _max_drawdown_pct(equity_series: List[float]) -> float:
    if not equity_series:
        return 0.0
    peak = equity_series[0]
    worst = 0.0
    for val in equity_series:
        if val > peak:
            peak = val
        if peak > 0:
            dd = (val / peak - 1.0) * 100.0
            if dd < worst:
                worst = dd
    return worst


def _action_signature(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    sig = []
    for item in items or []:
        sym = str(item.get("symbol") or "").upper()
        alloc = _safe_float(item.get("suggested_alloc_cny"))
        verdict = str(item.get("verdict") or "").upper()
        direction = "SELL" if verdict in {"SELL", "TRIM"} or alloc < 0 else "BUY"
        units = int(round(_safe_float(
            item.get("execution_units")
            or (item.get("portfolio_optimizer") or {}).get("units")
        )))
        if units > 0:
            sig.append({"symbol": sym, "direction": direction, "units": units})
    return sorted(sig, key=lambda x: (x["symbol"], x["direction"], x["units"]))


def _execute_shadow_fills(
    state: Dict[str, Any],
    actionable: List[Dict[str, Any]],
    prices: Dict[str, Dict[str, Any]],
    session_date: str,
    moment: datetime,
) -> List[Dict[str, Any]]:
    if not actionable:
        return []
    holdings = state["shadow_holdings"]
    by_sym = {str(h["symbol"]).upper(): h for h in holdings}
    cash = float(state["shadow_cash"])
    trades = state["shadow_trades"]
    next_id = max((int(t.get("id", 0)) for t in trades), default=0) + 1
    bought_today = Counter()
    for t in trades:
        if str(t.get("trade_date"))[:10] == session_date and str(t.get("direction")).upper() == "BUY":
            bought_today[str(t["symbol"]).upper()] += _safe_float(t.get("units"))

    fills: List[Dict[str, Any]] = []
    for item in actionable:
        sym = str(item.get("symbol") or "").upper()
        if not is_ashare({"symbol": sym, "market": item.get("market", "a")}):
            continue
        alloc = _safe_float(item.get("suggested_alloc_cny"))
        verdict = str(item.get("verdict") or "").upper()
        side = -1 if verdict in {"SELL", "TRIM"} or alloc < 0 else 1
        raw_units = int(round(_safe_float(
            item.get("execution_units")
            or (item.get("portfolio_optimizer") or {}).get("units")
        )))
        px = _safe_float((prices.get(sym) or {}).get("price"))
        if px <= 0 or raw_units <= 0:
            continue

        h_obj = by_sym.get(sym)
        held = _safe_float(h_obj.get("units")) if h_obj else 0.0
        if side < 0:
            sellable = max(0.0, held - bought_today.get(sym, 0.0))
            allow_odd = bool((item.get("portfolio_optimizer") or {}).get("allow_odd_lot_exit"))
            req_sell = min(raw_units, int(math.floor(sellable + 1e-6)))
            if allow_odd and not sym.startswith(("688", "689")) and abs(req_sell - sellable) < 1e-6:
                qty = req_sell
            else:
                qty = enforce_ashare_order_qty(sym, -1, req_sell, held)
            if qty <= 0 or h_obj is None:
                continue
            fill_px = px * (1.0 - PARAMETERS.slippage_rate)
            gross_amt = qty * fill_px
            fee = max(PARAMETERS.minimum_fee_cny, gross_amt * PARAMETERS.fee_rate)
            cash += gross_amt - fee
            h_obj["units"] = max(0.0, held - qty)
            direction = "SELL"
        else:
            fill_px = px * (1.0 + PARAMETERS.slippage_rate)
            qty = enforce_ashare_order_qty(sym, 1, raw_units, held)
            if qty <= 0:
                continue
            gross_amt = qty * fill_px
            fee = max(PARAMETERS.minimum_fee_cny, gross_amt * PARAMETERS.fee_rate)
            if gross_amt + fee > cash + 1e-6:
                max_afford = max(0.0, cash - PARAMETERS.minimum_fee_cny) / (fill_px * (1.0 + PARAMETERS.fee_rate))
                qty = enforce_ashare_order_qty(sym, 1, int(max_afford // 100) * 100, held)
                if qty <= 0:
                    continue
                gross_amt = qty * fill_px
                fee = max(PARAMETERS.minimum_fee_cny, gross_amt * PARAMETERS.fee_rate)
            cash -= gross_amt + fee
            if h_obj is None:
                h_obj = {"symbol": sym, "name": str(item.get("name") or sym), "market": "a", "units": 0.0, "cost_basis": fill_px}
                holdings.append(h_obj)
                by_sym[sym] = h_obj
            new_units = held + qty
            h_obj["cost_basis"] = ((held * _safe_float(h_obj.get("cost_basis"), fill_px)) + gross_amt + fee) / new_units
            h_obj["units"] = new_units
            bought_today[sym] += qty
            direction = "BUY"

        trade_rec = {
            "id": next_id,
            "symbol": sym,
            "direction": direction,
            "units": float(qty),
            "trade_date": session_date,
            "ts": moment.isoformat(timespec="seconds"),
            "price": round(fill_px, 4),
            "fee": round(fee, 2),
            "source": "shadow_p7",
        }
        next_id += 1
        trades.append(trade_rec)
        fills.append(trade_rec)

    state["shadow_holdings"] = [h for h in holdings if _safe_float(h.get("units")) > 0]
    state["shadow_cash"] = round(cash, 4)
    return fills


def evaluate_4week_comparison(
    state: Dict[str, Any],
    *,
    report_md_path: Path = REPORT_MD_PATH,
    report_json_path: Path = REPORT_JSON_PATH,
) -> Dict[str, Any]:
    """Compare 4-week live Route B vs isolated P7 shadow and write comparison reports."""
    init_eq = max(1e-6, _safe_float(state.get("initial_equity"), 1.0))
    daily_nav = state.get("daily_nav") or {}
    all_dates = sorted(daily_nav)
    complete_dates = [d for d in all_dates if not (daily_nav[d] or {}).get("incomplete")]
    dates = complete_dates if complete_dates else all_dates
    incomplete_days = sum(1 for d in all_dates if (daily_nav[d] or {}).get("incomplete"))
    live_curve = [init_eq] + [_safe_float(daily_nav[d]["live_equity"], init_eq) for d in dates]
    shadow_curve = [init_eq] + [_safe_float(daily_nav[d]["shadow_equity"], init_eq) for d in dates]

    live_end = live_curve[-1]
    shadow_end = shadow_curve[-1]
    live_ret = (live_end / init_eq - 1.0) * 100.0
    shadow_ret = (shadow_end / init_eq - 1.0) * 100.0
    live_dd = _max_drawdown_pct(live_curve)
    shadow_dd = _max_drawdown_pct(shadow_curve)
    ret_diff = live_ret - shadow_ret
    dd_diff = live_dd - shadow_dd  # positive = live drawdown shallower (better)

    live_trades = max(0, int(state.get("live_trade_count_since_start", 0)))
    shadow_trades = sum(1 for t in (state.get("shadow_trades") or []) if t.get("source") == "shadow_p7")
    diffs = list(state.get("operation_diffs") or [])
    live_errors = int(state.get("live_plan_errors", 0))

    reasons: List[str] = []
    if live_ret < shadow_ret:
        reasons.append(f"4周实盘收益率({live_ret:+.2f}%)低于P7影子({shadow_ret:+.2f}%)")
    if live_dd < shadow_dd - 1.0:
        reasons.append(f"4周实盘最大回撤({live_dd:.2f}%)深于P7影子({shadow_dd:.2f}%)超过1.0pp")
    if live_dd <= -15.0:
        reasons.append(f"4周实盘最大回撤({live_dd:.2f}%)跌破-15.0%警戒线")
    if live_errors > 0:
        reasons.append(f"实盘路线B累计发生{live_errors}次计划/求解异常")

    below_expectation = bool(reasons)
    evaluation = {
        "evaluated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "start_date": state.get("start_date", ""),
        "end_date": dates[-1] if dates else state.get("start_date", ""),
        "active_weeks": list(state.get("active_weeks") or []),
        "completed_cycles": int(state.get("completed_cycles", 0)),
        "initial_equity_cny": round(init_eq, 2),
        "live_equity_cny": round(live_end, 2),
        "shadow_equity_cny": round(shadow_end, 2),
        "live_return_pct": round(live_ret, 4),
        "shadow_return_pct": round(shadow_ret, 4),
        "return_diff_pp": round(ret_diff, 4),
        "live_max_dd_pct": round(live_dd, 4),
        "shadow_max_dd_pct": round(shadow_dd, 4),
        "dd_diff_pp": round(dd_diff, 4),
        "live_trades": live_trades,
        "shadow_trades": shadow_trades,
        "operation_diff_count": len(diffs),
        "live_plan_errors": live_errors,
        "incomplete_days": incomplete_days,
        "below_expectation": below_expectation,
        "reasons": reasons,
    }

    lines = [
        "# 路线 B（E30_CV_IV）vs 影子 P7 — 4 周实盘对照报告",
        "",
        f"- 统计区间: `{evaluation['start_date']}` 至 `{evaluation['end_date']}`（完成周期: {evaluation['completed_cycles']} 周）",
        f"- 结论: **{'低于预期（已触发弹窗提醒）' if below_expectation else '符合/优于预期'}**",
        "",
        "| 指标 | 实盘路线 B (`ashare_e30_cv_iv_v1`) | 影子原生产 P7 | 差值 (B - P7) |",
        "|---|---:|---:|---:|",
        f"| 累计收益率 | {live_ret:+.2f}% | {shadow_ret:+.2f}% | {ret_diff:+.2f} pp |",
        f"| 最大回撤 | {live_dd:.2f}% | {shadow_dd:.2f}% | {dd_diff:+.2f} pp |",
        f"| 期末权益 (CNY) | {live_end:,.2f} | {shadow_end:,.2f} | {live_end - shadow_end:+,.2f} |",
        f"| 成交笔数 | {live_trades} | {shadow_trades} | {live_trades - shadow_trades:+d} |",
        "",
        f"- 盘中实盘操作差异记录数: **{len(diffs)}**",
        f"- 实盘路线 B 异常次数: **{live_errors}**",
    ]
    if reasons:
        lines.extend(["", "## 低于预期触发项", *[f"- {r}" for r in reasons]])
    if diffs:
        lines.extend(["", "## 最近操作差异样本（最多 15 条）"])
        for d in diffs[-15:]:
            lines.append(
                f"- `{d.get('date')}` `{d.get('time')}` | B={d.get('live_actions')} | P7={d.get('shadow_actions')}"
            )

    report_md_path.parent.mkdir(parents=True, exist_ok=True)
    report_md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    atomic_write_json(report_json_path, evaluation)
    return evaluation


def run_shadow_p7_round(
    *,
    config: Dict[str, Any],
    prices: Dict[str, Dict[str, Any]],
    all_stocks: List[Dict[str, Any]],
    real_holdings: List[Dict[str, Any]],
    real_cash: float,
    real_pending_cash: float,
    real_trades: List[Dict[str, Any]],
    real_actionable: List[Dict[str, Any]],
    real_plan: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
    tracker_path: Path = SHADOW_P7_TRACKER_PATH,
    alloc_state_path: Path = SHADOW_P7_ALLOC_STATE_PATH,
    factor_state_path: Path = SHADOW_P7_FACTOR_STATE_PATH,
    report_md_path: Path = REPORT_MD_PATH,
    report_json_path: Path = REPORT_JSON_PATH,
    history_loader: Optional[Callable[[str], Any]] = None,
    notify_fn: Optional[Callable[[str, str], None]] = None,
    min_sessions_per_week: int = MIN_SESSIONS_PER_FULL_WEEK,
    prefetched_histories: Optional[Dict[str, Any]] = None,
    entry_gates_by_symbol: Optional[Dict[str, Dict[str, Any]]] = None,
    entry_gate_fn: Optional[Callable[[str], bool]] = None,
    gate_contexts_by_symbol: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Advance the isolated P7 shadow portfolio by one monitor round and check 4-week milestone."""
    if os.getenv("PYTEST_CURRENT_TEST") and tracker_path == SHADOW_P7_TRACKER_PATH:
        tmp_dir = Path(tempfile.gettempdir()) / "openinvest_pytest_shadow_p7"
        tracker_path = tmp_dir / tracker_path.name
        alloc_state_path = tmp_dir / alloc_state_path.name
        factor_state_path = tmp_dir / factor_state_path.name
        report_md_path = tmp_dir / report_md_path.name
        report_json_path = tmp_dir / report_json_path.name

    moment = _local(now)
    _, _, open_now = _clock(moment)
    session = _valuation_session(moment)
    target_cycles = max(1, int(config.get("ashare_shadow_cycles", 4) or 4))
    trading_mode = normalize_trading_mode(config.get("trading_mode", DEFAULT_TRADING_MODE))

    cur_shadow = shadow_model_key(config)
    cur_primary = active_model_key(config)
    if tracker_path.exists():
        state = json.loads(tracker_path.read_text(encoding="utf-8"))
    else:
        state = {}

    if not cur_shadow:
        if state.get("initialized") and not state.get("invalidated_reason"):
            state["invalidated_reason"] = "shadow_disabled"
            state["invalidated_at"] = moment.isoformat(timespec="seconds")
            atomic_write_json(tracker_path, state)
        return {"enabled": False}
    if cur_primary == cur_shadow:
        if state.get("initialized") and not state.get("invalidated_reason"):
            state["invalidated_reason"] = "model_binding_changed"
            state["invalidated_at"] = moment.isoformat(timespec="seconds")
            atomic_write_json(tracker_path, state)
        return {
            "enabled": False,
            "paused_reason": "primary_matches_shadow",
            "current_primary_model": cur_primary,
            "shadow_model": cur_shadow,
        }

    if state.get("initialized") and state.get("invalidated_reason"):
        log.warning("影子 P7 先前周期因 %s 失效，现按当前配置重置基线重新开始 4 周对照", state.get("invalidated_reason"))
        state = {}
        for stale_path in (alloc_state_path, factor_state_path):
            try:
                if Path(stale_path).exists():
                    Path(stale_path).unlink()
            except OSError:
                pass
    elif state.get("initialized"):
        expected_primary = state.get("primary_model") or ROUTE_B_MODEL_KEY
        expected_shadow = state.get("shadow_model") or MODEL_KEY
        if cur_primary != expected_primary or cur_shadow != expected_shadow:
            log.warning(
                "影子 P7 模型绑定变化，暂停并作废当前对照周期: primary %s->%s, shadow %s->%s",
                expected_primary, cur_primary, expected_shadow, cur_shadow,
            )
            state["invalidated_reason"] = "model_binding_changed"
            state["invalidated_at"] = moment.isoformat(timespec="seconds")
            atomic_write_json(tracker_path, state)
            return {
                "enabled": False,
                "paused_reason": "model_binding_changed",
                "expected_primary_model": expected_primary,
                "current_primary_model": cur_primary,
                "expected_shadow_model": expected_shadow,
                "current_shadow_model": cur_shadow,
                "completed_cycles": int(state.get("completed_cycles", 0)),
                "target_cycles": target_cycles,
                "evaluation_done": bool(state.get("evaluation_done")),
            }

    last_known_prices: Dict[str, float] = {
        str(k).upper(): _safe_float(v)
        for k, v in (state.get("last_known_prices") or {}).items()
        if _safe_float(v) > 0
    }
    for k, info in (prices or {}).items():
        px = _fresh_price(info, moment=moment)
        if px > 0:
            last_known_prices[str(k).upper()] = px

    if not state.get("initialized"):
        norm_holdings = _normalize_holdings(real_holdings)
        norm_trades = _normalize_trades(real_trades)
        init_eq, init_missing = _portfolio_equity_with_status(
            norm_holdings, real_cash, real_pending_cash, prices,
            last_known_prices=last_known_prices, now=moment,
        )
        if init_missing:
            log.warning("影子 P7 首次初始化延迟：持仓缺少有效现价 %s", init_missing)
            return {
                "enabled": True,
                "initialized": False,
                "deferred_reason": "missing_initial_prices",
                "missing_price_symbols": init_missing,
                "session": session,
                "iso_week": _iso_week_label(session),
                "completed_cycles": 0,
                "target_cycles": target_cycles,
                "evaluation_done": False,
            }
        init_pending = round(max(0.0, _safe_float(real_pending_cash)), 4)
        state = {
            "version": 1,
            "initialized": True,
            "primary_model": cur_primary,
            "shadow_model": cur_shadow,
            "start_date": session,
            "target_cycles": target_cycles,
            "initial_equity": round(init_eq, 4),
            "initial_trade_cursor": max((int(t.get("id", 0)) for t in norm_trades), default=0),
            "shadow_cash": round(max(0.0, _safe_float(real_cash)), 4),
            "shadow_pending_cash": init_pending,
            "shadow_pending_settle_date": _t2_settle_date(session) if init_pending > 0 else "",
            "shadow_holdings": norm_holdings,
            "shadow_trades": norm_trades,
            "last_known_prices": dict(last_known_prices),
            "active_weeks": [],
            "week_sessions": {},
            "completed_cycles": 0,
            "daily_nav": {},
            "operation_diffs": [],
            "live_trade_count_since_start": 0,
            "live_plan_errors": 0,
            "shadow_plan_errors": 0,
            "evaluation_done": False,
            "popup_sent_at": "",
        }
    else:
        state["last_known_prices"] = dict(last_known_prices)
        cur_shadow_pending = max(0.0, _safe_float(state.get("shadow_pending_cash")))
        if cur_shadow_pending > 0:
            settle_date = str(state.get("shadow_pending_settle_date") or "") or _t2_settle_date(
                str(state.get("start_date") or session)
            )
            cur_real_pending = max(0.0, _safe_float(real_pending_cash))
            if session >= settle_date:
                state["shadow_cash"] = round(_safe_float(state.get("shadow_cash")) + cur_shadow_pending, 4)
                state["shadow_pending_cash"] = 0.0
                state["shadow_pending_settle_date"] = ""
            elif cur_real_pending < cur_shadow_pending:
                settled = cur_shadow_pending - cur_real_pending
                state["shadow_pending_cash"] = round(cur_real_pending, 4)
                state["shadow_cash"] = round(_safe_float(state.get("shadow_cash")) + settled, 4)

    iso_week = _iso_week_label(session)
    active_weeks = list(state.get("active_weeks") or [])
    week_sessions = {k: list(v) for k, v in (state.get("week_sessions") or {}).items()}

    if prefetched_histories is not None:
        p7_factors = build_behavioral_factor_context(
            all_stocks,
            state_path=factor_state_path,
            now=moment,
            model_key=LEGACY_MODEL_KEY,
            histories_cache=prefetched_histories,
        )
    else:
        p7_factors = build_behavioral_factor_context(
            all_stocks, state_path=factor_state_path, now=moment, model_key=LEGACY_MODEL_KEY,
        )
    effective_history_loader = history_loader
    if effective_history_loader is None and prefetched_histories:
        def _cached_loader(sym: str) -> Any:
            key = str(sym).strip().upper()
            cached = prefetched_histories.get(key)
            if cached is not None and not getattr(cached, "empty", True):
                return cached
            from utils.market_data_provider import get_history_data
            return get_history_data(key, "2y")
        effective_history_loader = _cached_loader
    shadow_actionable: List[Dict[str, Any]] = []
    shadow_plan: Optional[Dict[str, Any]] = None
    shadow_round_ok = False
    missing_order_symbols: List[str] = []
    if p7_factors:
        try:
            shadow_plan = prepare_account_plan(
                account="shadow_p7",
                holdings=state["shadow_holdings"],
                trades=state["shadow_trades"],
                cash=state["shadow_cash"],
                pending_cash=state["shadow_pending_cash"],
                prices=prices,
                factors=p7_factors,
                trading_mode=trading_mode,
                state_path=alloc_state_path,
                now=moment,
                history_loader=effective_history_loader,
                model_key=MODEL_KEY,
            )
            results = []
            for sym, order in (shadow_plan.get("orders") or {}).items():
                sym_u = str(sym).upper()
                info = prices.get(sym) or prices.get(sym_u)
                rem_units = _safe_float((order or {}).get("remaining_units"))
                if _fresh_price(info, moment=moment) <= 0:
                    if abs(rem_units) > 0:
                        missing_order_symbols.append(sym_u)
                    continue
                dec = plan_decision(
                    shadow_plan,
                    symbol=sym,
                    price_info=info,
                    holdings=state["shadow_holdings"],
                    trades=state["shadow_trades"],
                    cash=state["shadow_cash"],
                    now=moment,
                    require_market_open=open_now,
                )
                if dec["verdict"] in {"BUY", "ACCUMULATE"}:
                    sym_u = str(sym).upper()
                    shadow_held_units = sum(
                        _safe_float(h.get("units"))
                        for h in state["shadow_holdings"]
                        if str(h.get("symbol") or "").upper() == sym_u
                    )
                    exp_ret = _safe_float((p7_factors.get(sym_u) or {}).get("expected_return_pct"))
                    gate_ok = True
                    if entry_gate_fn is not None:
                        gate_ok = bool(entry_gate_fn(sym_u))
                    elif shadow_held_units > 0:
                        gate_ok = True
                    elif gate_contexts_by_symbol is not None and isinstance(gate_contexts_by_symbol.get(sym_u), dict):
                        ctx = gate_contexts_by_symbol[sym_u]
                        crs = ctx.get("conditional_return_stats")
                        crs_obj = SimpleNamespace(**crs) if isinstance(crs, dict) else crs
                        gate_res = evaluate_right_side_trend_gate(
                            metrics=ctx.get("metrics") or {},
                            regime_brief=str(ctx.get("regime_brief") or ""),
                            optimizer_expected_return_pct=exp_ret,
                            entry_exit_points=ctx.get("entry_exit_points"),
                            conditional_return_stats=crs_obj,
                            quant_view=str(ctx.get("quant_view") or ""),
                            risk_view=str(ctx.get("risk_view") or ""),
                            cio_memo=str(ctx.get("cio_memo") or ""),
                            market="a",
                            is_holding=False,
                        )
                        gate_ok = bool(gate_res.allow)
                    elif entry_gates_by_symbol is not None:
                        g = entry_gates_by_symbol.get(sym_u) or {}
                        if g.get("mode") == "existing_position":
                            gate_ok = False
                            try:
                                if effective_history_loader is not None:
                                    df_hist = effective_history_loader(sym_u)
                                else:
                                    from utils.market_data_provider import get_history_data
                                    df_hist = get_history_data(sym_u, "2y")
                                hist_metrics = _metrics_from_history(df_hist, _safe_float(info.get("price")))
                                if hist_metrics is not None:
                                    gate_res = evaluate_right_side_trend_gate(
                                        metrics=hist_metrics,
                                        regime_brief="",
                                        optimizer_expected_return_pct=exp_ret,
                                        market="a",
                                        is_holding=False,
                                    )
                                    gate_ok = bool(gate_res.allow)
                            except Exception:
                                gate_ok = False
                        else:
                            gate_ok = bool(g.get("allow", False))
                    if not gate_ok:
                        dec = {
                            **dec,
                            "verdict": "HOLD",
                            "units": 0,
                            "alloc_cny": 0,
                            "reason": "right_side_gate_blocked",
                        }
                results.append({
                    "symbol": sym,
                    "market": "a",
                    "success": True,
                    "name": sym,
                    "verdict": dec["verdict"],
                    "suggested_alloc_cny": dec["alloc_cny"],
                    "portfolio_optimizer": dec,
                })
            shadow_eq = _portfolio_equity(
                state["shadow_holdings"], state["shadow_cash"], state["shadow_pending_cash"], prices,
            )
            bought_today = Counter()
            for t in state["shadow_trades"]:
                if str(t.get("trade_date"))[:10] == session and str(t.get("direction")).upper() == "BUY":
                    bought_today[str(t["symbol"]).upper()] += _safe_float(t.get("units"))
            shadow_actionable, _ = select_portfolio_plan_alerts(
                results=results,
                prices=prices,
                cash=state["shadow_cash"],
                stocks=state["shadow_holdings"],
                max_alerts=int(config.get("max_action_alerts", 4) or 4),
                portfolio_value=shadow_eq,
                same_day_bought_units_by_symbol=bought_today,
            )
            if shadow_plan is not None and not shadow_plan.get("exit_only"):
                shadow_round_ok = True
        except Exception as exc:
            shadow_round_ok = False
            shadow_actionable = []
            log.warning("影子 P7 轮次计算跳过: %s: %s", type(exc).__name__, exc)

    _, live_missing_pre = _portfolio_equity_with_status(
        real_holdings, real_cash, real_pending_cash, prices,
        last_known_prices=last_known_prices, now=moment,
    )
    _, shadow_missing_pre = _portfolio_equity_with_status(
        state["shadow_holdings"], state["shadow_cash"], state["shadow_pending_cash"],
        prices, last_known_prices=last_known_prices, now=moment,
    )
    pre_missing_symbols = sorted(set(live_missing_pre) | set(shadow_missing_pre) | set(missing_order_symbols))
    if pre_missing_symbols:
        shadow_round_ok = False

    live_round_ok = isinstance(real_plan, dict) and not real_plan.get("exit_only")
    comparison_round_ok = bool(shadow_round_ok) and bool(live_round_ok)

    if comparison_round_ok and open_now:
        if iso_week not in active_weeks:
            active_weeks.append(iso_week)
        cur_sessions = week_sessions.setdefault(iso_week, [])
        if session not in cur_sessions:
            cur_sessions.append(session)
            cur_sessions.sort()
    elif not shadow_round_ok and open_now:
        state["shadow_plan_errors"] = int(state.get("shadow_plan_errors", 0)) + 1
    state["active_weeks"] = active_weeks
    state["week_sessions"] = week_sessions
    state["completed_cycles"] = _count_completed_cycles(
        active_weeks, week_sessions, moment, min_sessions=max(1, int(min_sessions_per_week)),
    )

    if open_now and shadow_actionable:
        if shadow_round_ok:
            _execute_shadow_fills(state, shadow_actionable, prices, session, moment)
        elif shadow_plan is not None:
            legal_sells = [
                a for a in shadow_actionable
                if str(a.get("verdict") or "").upper() in {"SELL", "TRIM"}
                and _fresh_price(prices.get(str(a.get("symbol") or "").upper()), moment=moment) > 0
            ]
            if legal_sells:
                _execute_shadow_fills(state, legal_sells, prices, session, moment)

    live_eq, live_missing = _portfolio_equity_with_status(
        real_holdings, real_cash, real_pending_cash, prices,
        last_known_prices=last_known_prices, now=moment,
    )
    shadow_eq, shadow_missing = _portfolio_equity_with_status(
        state["shadow_holdings"], state["shadow_cash"], state["shadow_pending_cash"],
        prices, last_known_prices=last_known_prices, now=moment,
    )
    missing_price_symbols = sorted(set(live_missing) | set(shadow_missing) | set(missing_order_symbols))
    nav_complete = bool(comparison_round_ok) and not missing_price_symbols
    init_eq = max(1e-6, _safe_float(state["initial_equity"], live_eq))
    existing_nav = state["daily_nav"].get(session)
    if not (isinstance(existing_nav, dict) and not existing_nav.get("incomplete") and not nav_complete):
        state["daily_nav"][session] = {
            "live_equity": round(live_eq, 2),
            "shadow_equity": round(shadow_eq, 2),
            "live_return_pct": round((live_eq / init_eq - 1.0) * 100.0, 4),
            "shadow_return_pct": round((shadow_eq / init_eq - 1.0) * 100.0, 4),
            "incomplete": not nav_complete,
            "missing_price_symbols": missing_price_symbols,
            "updated_at": moment.isoformat(timespec="seconds"),
        }

    init_cursor = int(state.get("initial_trade_cursor", 0))
    state["live_trade_count_since_start"] = sum(
        1 for t in real_trades if int(t.get("id", 0)) > init_cursor
    )
    if not live_round_ok and open_now:
        state["live_plan_errors"] = int(state.get("live_plan_errors", 0)) + 1

    live_sig = _action_signature(real_actionable)
    shadow_sig = _action_signature(shadow_actionable)
    if live_sig != shadow_sig:
        diffs = list(state.get("operation_diffs") or [])
        last = diffs[-1] if diffs else None
        if not (last and last.get("date") == session and last.get("live_actions") == live_sig and last.get("shadow_actions") == shadow_sig):
            diffs.append({
                "date": session,
                "time": moment.strftime("%H:%M:%S"),
                "week": iso_week,
                "live_actions": live_sig,
                "shadow_actions": shadow_sig,
            })
            state["operation_diffs"] = diffs[-200:]

    evaluation = state.get("evaluation")
    if open_now and state["completed_cycles"] >= target_cycles and not state.get("evaluation_done") and nav_complete:
        evaluation = evaluate_4week_comparison(
            state, report_md_path=report_md_path, report_json_path=report_json_path,
        )
        state["evaluation_done"] = True
        state["evaluation"] = evaluation
        if evaluation["below_expectation"] and not state.get("popup_sent_at"):
            if notify_fn is None:
                from jobs.market_monitor_notify import send_windows_toast
                notify_fn = send_windows_toast
            title = "🚨 路线B 4周实盘复核：效果低于预期"
            body = (
                f"完成{evaluation['completed_cycles']}周对照({evaluation['start_date']}~{evaluation['end_date']}):\n"
                f"路线B收益 {evaluation['live_return_pct']:+.2f}% vs P7影子 {evaluation['shadow_return_pct']:+.2f}% "
                f"(差 {evaluation['return_diff_pp']:+.2f}pp)\n"
                f"最大回撤 {evaluation['live_max_dd_pct']:.2f}% vs P7影子 {evaluation['shadow_max_dd_pct']:.2f}%\n"
                f"触发原因: {'; '.join(evaluation['reasons'])}\n"
                f"详细报告: {report_md_path}"
            )
            try:
                notify_fn(title, body)
                state["popup_sent_at"] = moment.isoformat(timespec="seconds")
            except Exception as exc:
                log.warning("路线B 4周对比弹窗失败: %s", exc)

    tracker_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(tracker_path, state)
    return {
        "enabled": True,
        "session": session,
        "iso_week": iso_week,
        "completed_cycles": state["completed_cycles"],
        "target_cycles": target_cycles,
        "live_equity": round(live_eq, 2),
        "shadow_equity": round(shadow_eq, 2),
        "operation_diff_count": len(state.get("operation_diffs") or []),
        "evaluation_done": bool(state.get("evaluation_done")),
        "evaluation": evaluation,
        "shadow_plan_status": (shadow_plan or {}).get("solver", {}).get("status", ""),
    }


def _main() -> None:
    parser = argparse.ArgumentParser(description="Inspect or evaluate Route B vs Shadow P7 4-week tracker")
    parser.add_argument("--status", action="store_true", help="Print current tracker JSON summary")
    parser.add_argument("--force-eval", action="store_true", help="Run evaluation report on current tracker state")
    args = parser.parse_args()
    if not SHADOW_P7_TRACKER_PATH.exists():
        print(json.dumps({"initialized": False, "tracker_path": str(SHADOW_P7_TRACKER_PATH)}, ensure_ascii=False, indent=2))
        return
    state = json.loads(SHADOW_P7_TRACKER_PATH.read_text(encoding="utf-8"))
    if args.force_eval:
        ev = evaluate_4week_comparison(state)
        print(json.dumps(ev, ensure_ascii=False, indent=2))
        return
    summary = {
        "initialized": bool(state.get("initialized")),
        "start_date": state.get("start_date"),
        "active_weeks": state.get("active_weeks"),
        "week_session_counts": {k: len(v) for k, v in (state.get("week_sessions") or {}).items()},
        "completed_cycles": state.get("completed_cycles"),
        "target_cycles": state.get("target_cycles"),
        "operation_diff_count": len(state.get("operation_diffs") or []),
        "evaluation_done": bool(state.get("evaluation_done")),
        "popup_sent_at": state.get("popup_sent_at"),
        "evaluation": state.get("evaluation"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
