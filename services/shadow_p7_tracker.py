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
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from core.ashare_behavioral_factor import LEGACY_MODEL_KEY
from core.transaction_cost_portfolio import (
    MODEL_KEY, PARAMETERS, enforce_ashare_order_qty,
)
from jobs.market_monitor_alerts import select_portfolio_plan_alerts
from jobs.market_monitor_quotes import build_behavioral_factor_context
from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode
from services.ashare_allocation import (
    _clock, _local, is_ashare, plan_decision, prepare_account_plan, shadow_model_key,
)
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


def _portfolio_equity(
    holdings: List[Dict[str, Any]],
    cash: float,
    pending_cash: float,
    prices: Dict[str, Dict[str, Any]],
) -> float:
    total = max(0.0, _safe_float(cash)) + max(0.0, _safe_float(pending_cash))
    for h in holdings:
        units = _safe_float(h.get("units"))
        if units <= 0:
            continue
        sym = str(h.get("symbol") or "").upper()
        px = _safe_float((prices.get(sym) or {}).get("price"))
        if px <= 0:
            px = _safe_float(h.get("avg_cost") or h.get("cost_basis") or h.get("cost"))
        total += units * px
    return total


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
            qty = enforce_ashare_order_qty(sym, -1, min(raw_units, int(math.floor(sellable + 1e-6))), held)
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
    dates = sorted(daily_nav)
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
) -> Dict[str, Any]:
    """Advance the isolated P7 shadow portfolio by one monitor round and check 4-week milestone."""
    if not shadow_model_key(config):
        return {"enabled": False}
    if os.getenv("PYTEST_CURRENT_TEST") and tracker_path == SHADOW_P7_TRACKER_PATH:
        tmp_dir = Path(tempfile.gettempdir()) / "openinvest_pytest_shadow_p7"
        tracker_path = tmp_dir / tracker_path.name
        alloc_state_path = tmp_dir / alloc_state_path.name
        factor_state_path = tmp_dir / factor_state_path.name
        report_md_path = tmp_dir / report_md_path.name
        report_json_path = tmp_dir / report_json_path.name

    moment = _local(now)
    _, session, open_now = _clock(moment)
    target_cycles = max(1, int(config.get("ashare_shadow_cycles", 4) or 4))
    trading_mode = normalize_trading_mode(config.get("trading_mode", DEFAULT_TRADING_MODE))

    if tracker_path.exists():
        state = json.loads(tracker_path.read_text(encoding="utf-8"))
    else:
        state = {}

    if not state.get("initialized"):
        norm_holdings = _normalize_holdings(real_holdings)
        norm_trades = _normalize_trades(real_trades)
        init_eq = _portfolio_equity(norm_holdings, real_cash, real_pending_cash, prices)
        state = {
            "version": 1,
            "initialized": True,
            "shadow_model": MODEL_KEY,
            "start_date": session,
            "target_cycles": target_cycles,
            "initial_equity": round(init_eq, 4),
            "initial_trade_cursor": max((int(t.get("id", 0)) for t in norm_trades), default=0),
            "shadow_cash": round(max(0.0, _safe_float(real_cash)), 4),
            "shadow_pending_cash": round(max(0.0, _safe_float(real_pending_cash)), 4),
            "shadow_holdings": norm_holdings,
            "shadow_trades": norm_trades,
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

    iso_week = _iso_week_label(session)
    active_weeks = list(state.get("active_weeks") or [])
    week_sessions = {k: list(v) for k, v in (state.get("week_sessions") or {}).items()}
    if not week_sessions and state.get("daily_nav"):
        for d_str in sorted(state["daily_nav"]):
            wk = _iso_week_label(d_str)
            week_sessions.setdefault(wk, [])
            if d_str not in week_sessions[wk]:
                week_sessions[wk].append(d_str)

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
            for sym in shadow_plan.get("orders", {}):
                info = prices.get(sym)
                if not info or _safe_float(info.get("price")) <= 0:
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
                    gate_ok = True
                    if entry_gate_fn is not None:
                        gate_ok = bool(entry_gate_fn(sym_u))
                    elif entry_gates_by_symbol is not None and sym_u in entry_gates_by_symbol:
                        gate_ok = bool((entry_gates_by_symbol[sym_u] or {}).get("allow", False))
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
        except Exception as exc:
            log.warning("影子 P7 轮次计算跳过: %s: %s", type(exc).__name__, exc)

    shadow_valid = shadow_plan is not None and not shadow_plan.get("exit_only")
    if shadow_valid:
        if iso_week not in active_weeks:
            active_weeks.append(iso_week)
        cur_sessions = week_sessions.setdefault(iso_week, [])
        if session not in cur_sessions:
            cur_sessions.append(session)
            cur_sessions.sort()
    else:
        state["shadow_plan_errors"] = int(state.get("shadow_plan_errors", 0)) + 1
    state["active_weeks"] = active_weeks
    state["week_sessions"] = week_sessions
    state["completed_cycles"] = _count_completed_cycles(
        active_weeks, week_sessions, moment, min_sessions=max(1, int(min_sessions_per_week)),
    )

    if open_now and shadow_actionable:
        _execute_shadow_fills(state, shadow_actionable, prices, session, moment)

    live_eq = _portfolio_equity(real_holdings, real_cash, real_pending_cash, prices)
    shadow_eq = _portfolio_equity(
        state["shadow_holdings"], state["shadow_cash"], state["shadow_pending_cash"], prices,
    )
    init_eq = max(1e-6, _safe_float(state["initial_equity"], live_eq))
    state["daily_nav"][session] = {
        "live_equity": round(live_eq, 2),
        "shadow_equity": round(shadow_eq, 2),
        "live_return_pct": round((live_eq / init_eq - 1.0) * 100.0, 4),
        "shadow_return_pct": round((shadow_eq / init_eq - 1.0) * 100.0, 4),
        "updated_at": moment.isoformat(timespec="seconds"),
    }

    init_cursor = int(state.get("initial_trade_cursor", 0))
    state["live_trade_count_since_start"] = sum(
        1 for t in real_trades if int(t.get("id", 0)) > init_cursor
    )
    if real_plan is None or real_plan.get("exit_only"):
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
    if state["completed_cycles"] >= target_cycles and not state.get("evaluation_done"):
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
