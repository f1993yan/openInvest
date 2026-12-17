"""Account-specific weekly plans; completed orders never refill after manual sales."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from core.ashare_behavioral_factor import E30_MODEL_KEY, ENTRY_COUNT, LEGACY_MODEL_KEY, RETENTION_LIMIT
from core.transaction_cost_portfolio import (
    ACTIVE_MODEL_KEYS, MODEL_KEY, PARAMETERS, ROUTE_B_MODEL_KEY,
    compute_cv_exposure_cap, enforce_ashare_order_qty, historical_covariance,
    optimize_iv_ntz_portfolio, optimize_transaction_cost_portfolio,
)
from jobs.trading_mode import normalize_trading_mode, trading_mode_cash_reserve_ratio
from utils.safe_persistence import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "data" / "ashare_allocation_state.json"
MEMBERSHIP_POLICY = "fixed_top7_v1"
ROUTE_B_MEMBERSHIP_POLICY = "strict_top4_e30_v1"
TZ = ZoneInfo("Asia/Shanghai")
log = logging.getLogger(__name__)


def _load_monitor_config(config: dict | None = None) -> dict:
    if config is not None:
        return config
    try:
        return json.loads((ROOT / "jobs/market_monitor_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def active_model_key(config: dict | None = None) -> str:
    cfg = _load_monitor_config(config)
    choice = str(
        cfg.get("ashare_allocation_model")
        or os.getenv("INVEST_ASHARE_ALLOCATION_MODEL", ROUTE_B_MODEL_KEY)
    ).strip()
    if choice.lower() in {"legacy", "single_stock", "off", "disabled"}:
        return choice.lower()
    if choice == MODEL_KEY:
        return MODEL_KEY
    return ROUTE_B_MODEL_KEY if choice == ROUTE_B_MODEL_KEY else choice


def active_factor_model_key(config: dict | None = None) -> str:
    return E30_MODEL_KEY if active_model_key(config) == ROUTE_B_MODEL_KEY else LEGACY_MODEL_KEY


def shadow_model_key(config: dict | None = None) -> str:
    cfg = _load_monitor_config(config)
    if "ashare_shadow_model" in cfg:
        raw = cfg.get("ashare_shadow_model")
    else:
        raw = os.getenv("INVEST_ASHARE_SHADOW_MODEL", MODEL_KEY)
    choice = str(raw or "").strip()
    if choice.lower() in {"", "none", "off", "disabled"}:
        return ""
    return choice


def enabled(config: dict | None = None) -> bool:
    return active_model_key(config).lower() not in {"legacy", "single_stock", "off", "disabled"}


def is_ashare(stock: dict) -> bool:
    return str(stock.get("market") or "a").lower() in {"a", "cn", "ashare"} and len(str(stock.get("symbol", ""))) == 6


def _number(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def _local(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(TZ)
    return moment.replace(tzinfo=TZ) if moment.tzinfo is None else moment.astimezone(TZ)


def _clock(moment: datetime) -> tuple[str, str, bool]:
    import exchange_calendars as xcal

    calendar = xcal.get_calendar("XSHG")
    day = moment.date().isoformat()
    session = calendar.date_to_session(day, direction="previous")
    completed = session
    if session.date() == moment.date() and moment.time() < time(15, 0):
        completed = calendar.previous_session(session)
    effective = calendar.date_to_session(day, direction="next")
    if effective.date() == moment.date() and moment.time() > time(15, 0):
        effective = calendar.next_session(effective)
    open_now = (session.date() == moment.date()
                and (time(9, 30) <= moment.time() <= time(11, 30)
                     or time(13, 0) <= moment.time() <= time(15, 0)))
    return str(completed.date()), str(effective.date()), open_now


def _read(path: Path, expected_model: str = MODEL_KEY) -> dict:
    if not path.exists():
        return {"version": 1, "model": expected_model, "accounts": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("accounts"), dict):
        raise ValueError("invalid_allocation_state")
    current_model = data.get("model")
    if current_model != expected_model:
        if current_model in ACTIVE_MODEL_KEYS and expected_model in ACTIVE_MODEL_KEYS:
            log.info("A股组合状态切换 %s -> %s，重置周计划状态 %s", current_model, expected_model, path)
            return {"version": 1, "model": expected_model, "accounts": {}}
        raise ValueError("invalid_allocation_state")
    return data


def _revision(factors: dict, session: str, mode: str, model_key: str = MODEL_KEY) -> str:
    # Scores/mu update daily; only the activated membership revision resets a plan.
    target = {s: [_number(f.get("target_weight_pct")), str(f.get("target_revision") or "")]
              for s, f in sorted(factors.items()) if f.get("selected")}
    week = datetime.fromisoformat(session).isocalendar()[:2]
    key: list[Any] = [model_key, list(week), mode, target]
    first = next(iter(factors.values()), {})
    if model_key == ROUTE_B_MODEL_KEY:
        key.extend([ROUTE_B_MEMBERSHIP_POLICY, str(first.get("target_revision") or "")])
    elif "active_eligible_top7" in first:
        key.extend([MEMBERSHIP_POLICY, first["target_revision"], first["active_eligible_top7"]])
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:24]


def _retention_ranking(factors, selected, trusted):
    if not any("active_eligible_top7" in f for f in factors.values()):
        return None  # Legacy snapshot: never infer the frozen ranks from live scores.
    ranking = next(iter(factors.values())).get("active_eligible_top7")
    if (not trusted or not isinstance(ranking, list) or len(ranking) > RETENTION_LIMIT
            or any(not isinstance(s, str) or s not in factors for s in ranking)
            or len(set(ranking)) != len(ranking) or set(ranking[:ENTRY_COUNT]) != selected
            or any(f.get("active_eligible_top7") != ranking for f in factors.values())):
        raise ValueError("inconsistent_retention_ranking")
    return ranking


def _account_members(ranking, held):
    incumbents = [s for s in ranking[:RETENTION_LIMIT] if s in held]
    entrants = [s for s in ranking[:ENTRY_COUNT] if s not in held]
    return set((incumbents + entrants)[:ENTRY_COUNT])


def _confirmed_membership(factors, selected):
    """An incomplete score map alone is never proof that a holding left the target."""
    revisions = {f.get("target_revision") for f in factors.values()}
    return (bool(factors) and len(revisions) == 1 and bool(next(iter(revisions)))
            and all(f.get("active_target_members") == sorted(selected) for f in factors.values()))


class _RiskInputUnavailable(ValueError):
    pass


def _fetch_member_histories(symbols, history_loader, completed):
    with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as pool:
        try:
            histories = dict(zip(symbols, pool.map(history_loader, symbols)))
        except (TimeoutError, OSError) as exc:
            raise _RiskInputUnavailable("portfolio_history_fetch_failed") from exc
    if any(frame is None or frame.empty or str(frame.index[-1])[:10] < completed for frame in histories.values()):
        raise _RiskInputUnavailable("stale_portfolio_history")
    return histories


def _member_covariance(symbols, history_loader, completed, *, histories=None):
    loaded = histories if histories is not None else _fetch_member_histories(symbols, history_loader, completed)
    try:
        return historical_covariance(loaded, symbols, as_of=completed)
    except ValueError as exc:
        if str(exc) not in {"insufficient_covariance_history", "invalid_covariance_prices",
                            "insufficient_aligned_covariance_history", "nonfinite_covariance"}:
            raise
        raise _RiskInputUnavailable(str(exc)) from exc


def reconcile_plan(plan: dict, trades: list[dict], holdings: list[dict]) -> dict:
    """Consume fills by ledger id, never infer new buys from a cash increase."""
    cursor = int(plan.get("trade_cursor", 0))
    rows = sorted((t for t in trades if int(t.get("id", 0)) > cursor), key=lambda t: int(t.get("id", 0)))
    filled_by_symbol: dict[str, float] = {}
    for trade in rows:
        symbol = str(trade.get("symbol") or "").upper()
        signed = _number(trade.get("units")) * (1 if str(trade.get("direction")).upper() == "BUY" else -1)
        filled_by_symbol[symbol] = filled_by_symbol.get(symbol, 0.0) + signed
        order = plan.get("orders", {}).get(symbol)
        if order:
            remaining = _number(order.get("remaining_units"))
            if remaining*signed > 0:
                order["remaining_units"] = math.copysign(max(0, abs(remaining)-abs(signed)), remaining)
            elif remaining*signed < 0:
                order["remaining_units"] = 0
                order["cancel_reason"] = "manual_opposite_trade" if trade.get("source") == "user_explicit" else "opposite_trade"
        cursor = max(cursor, int(trade.get("id", 0)))
    plan["trade_cursor"] = cursor
    # Inventory changes not explained by net ledger fills (e.g. manual holding edit
    # in the same interval as a partial fill) invalidate that order cleanly.
    previous = plan.get("observed_units", {})
    actual = {str(h["symbol"]).upper(): _number(h.get("units")) for h in holdings}
    for s, order in plan.get("orders", {}).items():
        if s in previous and abs(_number(order.get("remaining_units"))) > 0.001:
            expected_units = previous[s] + filled_by_symbol.get(s, 0.0)
            if abs(actual.get(s, 0.0) - expected_units) > 0.001:
                order["remaining_units"] = 0
                order["cancel_reason"] = "inventory_changed_outside_plan"
    plan["observed_units"] = actual
    return plan


def prepare_account_plan(
    *, account: str, holdings: list[dict], trades: list[dict], cash: float,
    pending_cash: float, prices: dict, factors: dict, trading_mode: str = "active_profit",
    state_path: Path = STATE_PATH, now: datetime | None = None,
    history_loader: Callable | None = None,
    model_key: str = MODEL_KEY,
) -> dict:
    """Create/continue one weekly plan under a process-safe state lock."""
    import portalocker

    if model_key not in ACTIVE_MODEL_KEYS:
        raise ValueError(f"unsupported_allocation_model:{model_key}")
    is_route_b = model_key == ROUTE_B_MODEL_KEY
    moment = _local(now)
    completed, session, _ = _clock(moment)
    mode = normalize_trading_mode(trading_mode)
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(str(path)+".lock", timeout=30):
        state = _read(path, expected_model=model_key)
        previous = state["accounts"].get(account) or {}
        selected = {s for s, f in factors.items() if f.get("selected")}
        trusted = _confirmed_membership(factors, selected)
        if any("active_target_members" in f for f in factors.values()) and not trusted:
            raise ValueError("inconsistent_target_membership")
        ranking = None if is_route_b else _retention_ranking(factors, selected, trusted)
        revision = _revision(factors, session, mode, model_key=model_key)
        positions = {str(h["symbol"]).upper(): h for h in holdings}
        held_symbols = {s for s, h in positions.items() if is_ashare(h) and _number(h.get("units")) > 0}
        resuming = previous.get("revision") == revision
        if resuming:
            previous = reconcile_plan(previous, trades, holdings)
            if not previous.get("exit_only"):
                state["accounts"][account] = previous
                atomic_write_json(path, state)
                return previous
        if ranking is not None:
            # Recover an exit-only plan with the original slots, never today's inventory.
            selected = ({s for s, o in previous["orders"].items() if o["selected"]}
                        if resuming else _account_members(ranking, held_symbols))
        risk_error = ""
        if (not factors or not any(not f.get("low_confidence", True) for f in factors.values())
                or any(factors[s].get("low_confidence", True) for s in selected)):
            if not selected and factors and all(f.get("reason") == "insufficient_history" for f in factors.values()):
                raise ValueError("factor_unavailable_for_portfolio")
            if not trusted:
                raise ValueError("factor_unavailable_for_portfolio")
            risk_error = "factor_unavailable_for_portfolio"
        if len(selected) > ENTRY_COUNT:
            raise ValueError("invalid_top4_membership")
        from utils.market_data_provider import quote_is_stale
        symbols = sorted(selected | held_symbols)
        used_prices = {}
        for s, h in positions.items():
            if _number(h.get("units")) <= 0:
                continue
            price = _number((prices.get(s) or {}).get("price"))
            if price <= 0 or quote_is_stale(prices.get(s) or {}, now=moment, require_timestamp=False):
                raise ValueError("held_security_price_missing")
            used_prices[s] = price
        for s in symbols:
            price = _number((prices.get(s) or {}).get("price"))
            if price <= 0 or quote_is_stale(prices.get(s) or {}, now=moment, require_timestamp=False):
                raise ValueError("target_security_price_missing")
            used_prices[s] = price
        cash = max(0, _number(cash))
        total = cash+max(0, _number(pending_cash))+sum(_number(h.get("units"))*used_prices[s] for s, h in positions.items() if _number(h.get("units")) > 0)
        if total <= 0:
            raise ValueError("no_account_equity")
        current = {s: _number(positions.get(s, {}).get("units"))*used_prices[s]/total for s in symbols}
        budget = min(1, sum(current.values())+cash/total)
        reserve = max(0.05, trading_mode_cash_reserve_ratio(mode))
        if history_loader is None:
            from utils.market_data_provider import get_history_data
            # The provider's historical cutoff is exclusive, whereas the risk
            # input must include the last completed session's closing bar.
            cutoff = (datetime.fromisoformat(completed)+timedelta(days=1)).date().isoformat()
            history_loader = lambda s: get_history_data(s, "2y", as_of_date=cutoff, required_through=completed)
        import numpy as np
        covariance = np.zeros((len(symbols), len(symbols)))
        cv_info: dict[str, Any] = {}
        if selected and not risk_error:
            risk_symbols = sorted(selected)
            indices = [symbols.index(s) for s in risk_symbols]
            try:
                loaded_histories = _fetch_member_histories(risk_symbols, history_loader, completed)
                covariance[np.ix_(indices, indices)] = _member_covariance(
                    risk_symbols, history_loader, completed, histories=loaded_histories,
                )
                if is_route_b:
                    cv_info = compute_cv_exposure_cap(loaded_histories, risk_symbols, as_of=completed)
                    reserve = max(reserve, float(cv_info.get("cash_reserve_floor", 0.05)))
            except _RiskInputUnavailable as exc:
                if not trusted:
                    raise
                risk_error = str(exc)
        if risk_error:
            if not resuming or previous.get("solver", {}).get("input_error") != risk_error:
                log.warning("A股组合只允许已确认出榜的持仓退出 (%s): %s", account, risk_error)
            result = {"status": "exit_only", "input_error": risk_error,
                      "weights": {s: current[s] if s in selected else 0 for s in symbols}}
        elif is_route_b:
            result = optimize_iv_ntz_portfolio(
                symbols=symbols, current_weights=current, selected=selected,
                covariance=covariance, budget_fraction=budget, fixed_weight=1 - budget,
                cash_reserve=reserve,
            )
        else:
            result = optimize_transaction_cost_portfolio(symbols=symbols, current_weights=current,
                selected=selected, expected_returns_pct={s: _number(f.get("expected_return_pct")) for s, f in factors.items()},
                covariance=covariance, budget_fraction=budget, fixed_weight=1-budget, cash_reserve=reserve)
        orders = {}
        exit_reason = "outside_top4_exit" if is_route_b else (
            "outside_retention_exit" if ranking is not None else "outside_top4_exit"
        )
        for s in symbols:
            held = _number(positions.get(s, {}).get("units"))
            weight = result["weights"].get(s, 0)
            target = math.floor(total*weight/used_prices[s]/100)*100
            if risk_error and s in selected:
                target = held
            if ranking is not None and s in selected and s not in ranking[:ENTRY_COUNT] and held <= 0:
                # A sale during risk-data recovery cannot create a new rank 5-7 entry.
                target = weight = 0
            if target > held:
                legal = enforce_ashare_order_qty(s, 1, int(round(target - held)), held)
                target = held + legal
            elif target < held:
                legal = enforce_ashare_order_qty(s, -1, int(round(held - target)), held)
                target = held - legal
            remaining = target - held
            orders[s] = {"initial_units": held, "target_units": target, "remaining_units": remaining,
                         "target_weight_pct": weight*100, "selected": s in selected,
                         "reason": exit_reason if s not in selected else
                                   "risk_data_unavailable" if risk_error else
                                   "iv_ntz_rebalance" if is_route_b else "cost_regularized_rebalance"}
            if resuming and s not in selected and s in previous.get("orders", {}):
                # A partial fill or manual cancellation survives both a retry and recovery.
                orders[s] = previous["orders"][s]
        plan = {"model": model_key, "revision": revision, "account": account,
                "created_at": moment.isoformat(timespec="seconds"), "data_as_of": completed,
                "effective_at": f"{session}T09:30:00+08:00", "week": list(datetime.fromisoformat(session).isocalendar()[:2]),
                "trading_mode": mode, "cash_reserve": reserve, "equity_at_creation": total,
                "trade_cursor": max((int(t.get("id", 0)) for t in trades), default=0),
                "observed_units": {s: _number(h.get("units")) for s, h in positions.items()},
                "orders": orders, "solver": result, "exit_only": bool(risk_error)}
        if is_route_b:
            plan["membership_policy"] = ROUTE_B_MEMBERSHIP_POLICY
            if cv_info:
                plan["cv_exposure"] = cv_info
        elif ranking is not None:
            plan.update(membership_policy=MEMBERSHIP_POLICY, eligible_top7=ranking)
        state["model"] = model_key
        state["accounts"][account] = plan
        atomic_write_json(path, state)
        return plan


def plan_decision(
    plan: dict, *, symbol: str, price_info: dict, holdings: list[dict], trades: list[dict],
    cash: float, now: datetime | None = None, require_market_open: bool = True,
) -> dict:
    """Preview the remaining order with fresh inventory/cash/T+1 constraints."""
    plan = reconcile_plan(json.loads(json.dumps(plan)), trades, holdings)
    moment = _local(now)
    _, session, open_now = _clock(moment)
    symbol = str(symbol).upper()
    order = plan.get("orders", {}).get(symbol, {})
    remaining = _number(order.get("remaining_units"))
    held = next((_number(h.get("units")) for h in holdings if str(h.get("symbol")).upper() == symbol), 0)
    price = _number(price_info.get("price"))
    reason = "weekly_plan_complete" if remaining == 0 else str(order.get("reason", "waiting_for_plan"))
    if plan.get("exit_only") and order.get("selected"):
        reason = "risk_data_unavailable"
    plan_model = str(plan.get("model") or MODEL_KEY)
    units = abs(remaining)
    if remaining < 0:
        bought_today = sum(_number(t.get("units")) for t in trades if str(t.get("symbol")).upper() == symbol
            and str(t.get("direction")).upper() == "BUY" and str(t.get("trade_date"))[:10] == moment.date().isoformat())
        sellable = max(0, held - bought_today)
        raw_sellable = min(units, sellable)
        if not order.get("selected") and not symbol.startswith(("688", "689")) and abs(raw_sellable - sellable) < 1e-6:
            units = raw_sellable
        else:
            units = enforce_ashare_order_qty(symbol, -1, int(math.floor(raw_sellable + 1e-6)), held)
        if units < 0.001 and remaining:
            if sellable < 0.001:
                reason = "a_share_t1_wait"
            else:
                reason = "star_market_min_200_blocked" if symbol.startswith(("688", "689")) else "a_share_t1_wait"
        holding = next((h for h in holdings if str(h.get("symbol")).upper() == symbol), {})
        limit = (30 if symbol.startswith(("4", "8", "92")) else
                 20 if symbol.startswith(("300", "301", "688", "689")) else
                 5 if "ST" in str(holding.get("name", "")).upper() else 10)
        if _number(price_info.get("change_pct")) <= -limit+.15:
            units, reason = 0, "limit_down_sell_blocked"
    if price <= 0:
        units, reason = 0, "missing_price"
    if remaining > 0 and price > 0:
        reserve = _number(plan.get("equity_at_creation"))*_number(plan.get("cash_reserve"), .05)
        affordable = max(0, _number(cash)-reserve-PARAMETERS.minimum_fee_cny)/(price*(1+PARAMETERS.fee_rate+PARAMETERS.slippage_rate))
        raw_buy = int(min(units, affordable)//100)*100
        units = enforce_ashare_order_qty(symbol, 1, raw_buy, held)
        if units <= 0:
            reason = (
                "star_market_min_200_blocked"
                if symbol.startswith(("688", "689")) and raw_buy >= 100
                else "waiting_for_cash_or_board_lot"
            )
    if tuple(plan.get("week", [])) != tuple(datetime.fromisoformat(session).isocalendar()[:2]):
        units, reason = 0, "weekly_plan_expired"
    effective = datetime.fromisoformat(plan["effective_at"])
    if moment < effective:
        units, reason = 0, "waiting_for_effective_time"
    if require_market_open and not open_now:
        units, reason = 0, "market_closed"
    from utils.market_data_provider import quote_is_stale
    if price > 0 and quote_is_stale(price_info, now=moment, require_timestamp=False):
        units, reason = 0, "stale_quote"
    action = ("BUY" if held <= 0 else "ACCUMULATE") if remaining > 0 else ("SELL" if units >= held-0.001 else "TRIM")
    ranking = plan.get("eligible_top7", [])
    rank = ranking.index(symbol)+1 if symbol in ranking else 0
    if remaining > 0 and held <= 0 and rank > ENTRY_COUNT:
        units, reason = 0, "retention_requires_holding"
    return {"model": plan_model, "plan_revision": plan.get("revision", ""), "account": plan.get("account"),
            "membership_policy": plan.get("membership_policy", ""), "retention_rank": rank,
            "verdict": action if units > 0 else "HOLD", "units": units,
            "alloc_cny": (1 if remaining > 0 else -1)*units*price if units else 0,
            "target_weight_pct": _number(order.get("target_weight_pct")),
            "remaining_units": remaining, "reason": reason, "effective_at": plan.get("effective_at"),
            "cash_reserve": plan.get("cash_reserve", 0.05), "equity_at_creation": plan.get("equity_at_creation", 0),
            "data_as_of": plan.get("data_as_of"), "selected": bool(order.get("selected")),
            "allow_odd_lot_exit": remaining < 0 and not order.get("selected"),
            "fee_rate": PARAMETERS.fee_rate, "slippage_rate": PARAMETERS.slippage_rate,
            "minimum_fee_cny": PARAMETERS.minimum_fee_cny}


def preview_active_decision(symbol: str, *, account: str, price_info: dict,
                            state_path: Path = STATE_PATH, ledger: Any = None,
                            now: datetime | None = None, require_market_open: bool = True,
                            model_key: str | None = None) -> dict:
    owned = ledger is None
    expected_model = model_key or active_model_key()
    fallback_model = expected_model if expected_model in ACTIVE_MODEL_KEYS else MODEL_KEY
    try:
        state_file = Path(state_path)
        if not state_file.exists():
            return {"model": fallback_model, "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "portfolio_plan_not_ready"}
        raw_state = json.loads(state_file.read_text(encoding="utf-8"))
        plan_model = raw_state.get("model")
        if plan_model not in ACTIVE_MODEL_KEYS or (model_key is not None and plan_model != model_key):
            return {"model": fallback_model, "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "portfolio_plan_not_ready"}
        plan = (raw_state.get("accounts") or {}).get(account)
        if not plan or plan.get("model") != plan_model or plan.get("account") != account:
            return {"model": plan_model or fallback_model, "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "portfolio_plan_not_ready"}
        if Path(state_path) == STATE_PATH:
            config = json.loads((ROOT/"jobs/market_monitor_config.json").read_text(encoding="utf-8"))
            if normalize_trading_mode(config.get("trading_mode")) != plan.get("trading_mode"):
                return {"model": plan_model, "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "waiting_for_mode_plan"}
        if owned:
            from db.account_ledger import AccountLedger
            ledger = AccountLedger()
        return plan_decision(plan, symbol=symbol, price_info=price_info,
            holdings=ledger.list_holdings(account), trades=ledger.list_trades(account, limit=100000),
            cash=ledger.account_summary(account).get("cash_cny", 0), now=now,
            require_market_open=require_market_open)
    except Exception as exc:
        log.warning("A-share allocation preview unavailable: %s", type(exc).__name__)
        return {"model": fallback_model, "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "portfolio_plan_unavailable"}
    finally:
        if owned and ledger is not None:
            ledger.close()
