"""Runtime loop for the intraday market monitor."""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

from core.hk_spatio_temporal_factor import normalize_hk_symbol
from jobs.market_monitor_common import (
    AUTO_TRADE_REPEAT_COOLDOWN_MINUTES,
    CONFIG_PATH,
    INTERVAL_MINUTES,
    LATEST_WINDOW_PATH,
    LUNCH_END,
    LUNCH_START,
    MONITOR_POPUPS_ENABLED,
    TRADING_END,
    TRADING_START,
    _PROJECT_ROOT,
    log,
    _fmt_price,
    _safe_num,
)
from jobs.market_monitor_alerts import select_optimal_actionable_alerts
from jobs.market_monitor_entry_exit import (
    format_entry_exit_alert_body,
    load_entry_exit_alert_state,
    update_entry_exit_alert_state,
)
from jobs.market_monitor_guards import apply_limit_up_guard, apply_repeated_trade_guard
from jobs.market_monitor_notify import (
    is_scheduled_monitor_popup_time,
    send_action_required_email,
    send_windows_toast,
    should_send_monitor_summary_popup,
)
from jobs.market_monitor_quotes import (
    build_behavioral_factor_context,
    build_hk_spatio_factor_context,
    call_committee,
    fetch_sina_prices,
)
from jobs.market_monitor_snapshot import build_monitor_window_snapshot, write_monitor_window_snapshot, write_report
from jobs.market_monitor_news import MonitorNewsCache
from jobs.market_monitor_parallel import WORKERS, PREPARE_TIMEOUT_S, prepare_round
from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode

_NEWS_CACHE = MonitorNewsCache()


def _refresh_stale_prices(prices: Dict, symbols: List[str]) -> None:
    from utils.market_data_provider import quote_is_stale

    stale = [s for s in dict.fromkeys(symbols) if quote_is_stale(prices.get(s) or {})]
    if not stale:
        return
    try:
        refreshed = fetch_sina_prices(stale) or {}
    except Exception as exc:
        log.warning("监控报价刷新失败: %s", type(exc).__name__)
        refreshed = {}
    for symbol in stale:
        quote = refreshed.get(symbol) or {}
        if quote_is_stale(quote):
            prices[symbol] = {**prices.get(symbol, {}), "is_stale": True}
        else:
            prices[symbol] = quote
    log.info("已重新核对 %s 只标的的过期报价", len(stale))


def _recheck_portfolio_result(result: Dict, *, price_info: Dict, ledger: Any,
                            is_holding: bool, account: str = "real",
                            expected_model: Optional[str] = None) -> None:
    """Revalidate frozen orders after slow analysis, keeping entry permissions."""
    from core.transaction_cost_portfolio import ACTIVE_MODEL_KEYS, portfolio_decision_as_optimizer
    from core.decision_synthesis import synthesize_decision
    from services.ashare_allocation import preview_active_decision

    audit = result.get("portfolio_optimizer") or {}
    if (audit.get("model") not in ACTIVE_MODEL_KEYS or not result.get("success")
            or result.get("execution_blocked") or ledger is None
            or audit.get("reason") == "portfolio_plan_unavailable"):
        return
    if expected_model is not None and audit.get("model") != expected_model:
        decision = {**audit, "verdict": "WAIT", "units": 0, "alloc_cny": 0,
                    "reason": "portfolio_plan_unavailable"}
    else:
        decision = preview_active_decision(result["symbol"], account=account,
                                           price_info=price_info, ledger=ledger,
                                           model_key=expected_model or audit.get("model"))
        if audit.get("plan_revision") != decision.get("plan_revision"):
            decision = {**decision, "verdict": "WAIT", "units": 0, "alloc_cny": 0,
                        "reason": "portfolio_plan_unavailable"}
    optimizer = portfolio_decision_as_optimizer(decision, price=_safe_num(price_info.get("price")),
        factor=SimpleNamespace(**(result.get("behavioral_factor") or {})))
    verdict, alloc = optimizer.verdict, optimizer.alloc_cny
    gate = result.get("right_side_trend_gate") or {}
    if verdict in {"BUY", "ACCUMULATE"} and not gate.get("allow", False):
        verdict, alloc = "HOLD", 0
    result.update(verdict=verdict, confidence=optimizer.confidence, suggested_alloc_cny=alloc,
                  portfolio_optimizer=decision, price_info=price_info)
    synthesis = synthesize_decision(symbol=result["symbol"], name=result.get("name", ""),
        optimizer=optimizer, parsed={"verdict": verdict, "alloc_cny": alloc},
        entry_exit_points=result.get("entry_exit_points") or {}, right_side_gate=gate,
        optimizer_review=result.get("optimizer_review", ""), is_holding=is_holding,
        current_price=_safe_num(price_info.get("price")), portfolio_optimizer=decision)
    result["decision_synthesis"] = synthesis.as_dict()
    memo = result.get("cio_memo") or ""
    memo = re.sub(r"(?m)^\[PORTFOLIO_OPTIMIZER\]\n[^\n]*",
                  lambda _: "[PORTFOLIO_OPTIMIZER]\n" + json.dumps(decision, ensure_ascii=False), memo)
    memo = memo.split("\n\n[DECISION_SYNTHESIS]", 1)[0]
    result["cio_memo"] = memo + synthesis.audit_text()


def _config_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "enable", "enabled", "开", "开启"}:
        return True
    if text in {"0", "false", "no", "n", "off", "disable", "disabled", "关", "关闭"}:
        return False
    return default

SECTOR_CACHE_PATH = _PROJECT_ROOT / "data" / "sector_cache.json"
if not SECTOR_CACHE_PATH.exists():
    _android_sector_cache = Path("/data/data/com.f1993yan.openInvest/files/sector_cache.json")
    if _android_sector_cache.exists():
        SECTOR_CACHE_PATH = _android_sector_cache


def _clean_sector(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in {"", "unknown", "none", "null", "-"} or text in {"未分组", "全局"} else text


def _symbol_variants(symbol: Any) -> List[str]:
    text = str(symbol or "").strip().upper()
    if not text:
        return []
    variants = [text]
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) == 6:
        variants.extend([digits, f"SH{digits}", f"SZ{digits}", f"{digits}.SH", f"{digits}.SZ", f"{digits}.SS"])
    out: List[str] = []
    for item in variants:
        if item and item not in out:
            out.append(item)
    return out


def _sector_lookup(sector_mapping: Dict[str, str], symbol: Any) -> str:
    for key in _symbol_variants(symbol):
        sector = _clean_sector(sector_mapping.get(key))
        if sector:
            return sector
    return ""


def load_sector_cache_mapping(path: Path = SECTOR_CACHE_PATH) -> Dict[str, str]:
    """Load ignored Eastmoney sector mapping used by weekly optimization."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"东方财富板块缓存读取失败: {exc}")
        return {}
    mapping = data.get("mapping") if isinstance(data, dict) else {}
    if not isinstance(mapping, dict):
        return {}
    return {
        str(symbol).strip(): _clean_sector(sector)
        for symbol, sector in mapping.items()
        if str(symbol).strip() and _clean_sector(sector)
    }


def apply_sector_cache_to_stocks(
    stocks: List[Dict[str, Any]],
    sector_mapping: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Return runtime stock rows whose sector matches weekly Eastmoney mapping.

    This keeps config/ledger files untouched while making committee context,
    alert distribution, and monitor-window display use the same sector key.
    """
    out: List[Dict[str, Any]] = []
    for stock in stocks:
        row = dict(stock)
        symbol = str(row.get("symbol") or "").strip()
        cached_sector = _sector_lookup(sector_mapping, symbol)
        if cached_sector and str(row.get("market", "a")).lower() == "a":
            original_sector = _clean_sector(row.get("sector"))
            if original_sector and original_sector != cached_sector:
                row.setdefault("config_sector", original_sector)
            row["sector"] = cached_sector
            row.setdefault("sector_source", "eastmoney_sector_cache")
        out.append(row)
    return out

def is_trading_time() -> bool:
    """判断当前是否在交易时段内（交易日 9:30-15:00）"""
    from utils.market_calendar import is_trading_day
    now = datetime.now()
    if not is_trading_day("XSHG", now.date()):
        return False
    t = now.time()
    return TRADING_START <= t <= TRADING_END


def wait_until_next_round():
    """等待到下一个监控间隔边界"""
    now = datetime.now()
    interval = max(1, INTERVAL_MINUTES)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_minutes = now.hour * 60 + now.minute
    next_slot_minutes = ((elapsed_minutes // interval) + 1) * interval
    target = day_start + timedelta(minutes=next_slot_minutes)
    # 如果下一个整点在收盘后，强制改为14:50（末轮盯盘）
    target_end = now.replace(hour=TRADING_END.hour, minute=TRADING_END.minute, second=0, microsecond=0)
    if target > target_end:
        target = target_end
    wait_sec = (target - now).total_seconds()
    if wait_sec > 0:
        log.info(f"等待 {wait_sec / 60:.1f} 分钟到 {target.strftime('%H:%M')}")
        time.sleep(wait_sec)


def load_config() -> Dict:
    """加载持仓配置"""
    if CONFIG_PATH.exists():
        for enc in ("utf-8", "utf-8-sig", "gbk", "cp936"):
            try:
                with open(CONFIG_PATH, "r", encoding=enc) as f:
                    return json.load(f)
            except UnicodeDecodeError:
                continue
        with open(CONFIG_PATH, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    else:
        log.error(f"配置文件不存在: {CONFIG_PATH}")
        sys.exit(1)


def build_holdings_list(holdings: List[Dict], exclude_symbol: str) -> List[Dict]:
    """构建 holdings 列表（排除当前分析的标的）"""
    return [
        {
            "symbol": h["symbol"],
            "name": h["name"],
            "weight_pct": h["position_pct"],
            "cost": h["cost"],
        }
        for h in holdings
        if h["symbol"] != exclude_symbol
    ]


def _sync_config_account_fields(config: Dict, account_stocks: List[Dict]) -> Dict:
    """Return a monitor config view backed by real-account holdings."""
    updated = dict(config)
    by_symbol = {s["symbol"]: s for s in account_stocks}
    updated["holdings"] = [
        by_symbol.get(s.get("symbol"), s)
        for s in config.get("holdings", [])
    ]
    updated["watchlist"] = [
        by_symbol.get(s.get("symbol"), s)
        for s in config.get("watchlist", [])
    ]
    return updated


def _with_sector_cache(config: Dict, sector_mapping: Dict[str, str]) -> Dict:
    if not sector_mapping:
        return config
    updated = dict(config)
    updated["holdings"] = apply_sector_cache_to_stocks(list(config.get("holdings", []) or []), sector_mapping)
    updated["watchlist"] = apply_sector_cache_to_stocks(list(config.get("watchlist", []) or []), sector_mapping)
    return updated


def _same_day_bought_units_by_symbol(ledger: Any, *, account: str, trade_date: str) -> Dict[str, float]:
    if ledger is None:
        return {}
    try:
        trades = ledger.list_trades(account, limit=1000)
    except Exception as e:  # noqa: BLE001
        log.warning(f"读取当日成交失败，跳过A股T+1提醒约束: {e}")
        return {}
    bought: Dict[str, float] = {}
    for trade in trades:
        if str(trade.get("trade_date") or "")[:10] != trade_date:
            continue
        if str(trade.get("direction") or "").upper() != "BUY":
            continue
        symbol = str(trade.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        bought[symbol] = bought.get(symbol, 0.0) + _safe_num(trade.get("units"))
    return bought


def _parse_trade_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)
    except ValueError:
        return None


def _recent_real_trades_by_symbol(
    ledger: Any,
    *,
    account: str,
    trade_date: str,
    cooldown_minutes: int = AUTO_TRADE_REPEAT_COOLDOWN_MINUTES,
) -> Dict[str, Dict[str, Any]]:
    if ledger is None:
        return {}
    try:
        trades = ledger.list_trades(account, limit=1000)
    except Exception as e:  # noqa: BLE001
        log.warning(f"读取真实成交失败，跳过反向交易冷却提醒约束: {e}")
        return {}
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max(0, cooldown_minutes))
    recent: Dict[str, Dict[str, Any]] = {}
    for trade in trades:
        symbol = str(trade.get("symbol") or "").strip().upper()
        if not symbol or symbol in recent:
            continue
        same_day = str(trade.get("trade_date") or "")[:10] == trade_date[:10]
        ts = _parse_trade_ts(trade.get("ts"))
        in_window = bool(ts and cooldown_minutes > 0 and ts >= cutoff)
        if same_day or in_window:
            recent[symbol] = trade
    return recent


ROUND_TARGET_S = 240


class _RoundTiming:
    """Non-overlapping wall times. The 240s target is observational only."""

    def __init__(self):
        self.started = self.mark = time.perf_counter()
        self.stage = "setup"
        self.durations = {}
        self.status = "ok"
        self.counts = {}
        self.batch = None

    def enter(self, stage):
        now = time.perf_counter()
        self.durations[self.stage] = round(now - self.mark, 3)
        self.stage, self.mark = stage, now

    def finish(self, stamp):
        self.enter("end")
        total = self.mark - self.started
        if self.batch is not None:
            self.counts.update(parallel_used=self.batch.used, repairs_saved=self.batch.repairs_saved)
        if self.status == "ok" and self.counts.get("failed_symbols"):
            self.status = "partial"
        record = dict(start=stamp, status=self.status, total_s=round(total, 3),
                      target_s=ROUND_TARGET_S, under_target=self.status == "ok" and total < ROUND_TARGET_S,
                      stages_s=self.durations, **self.counts)
        emit = log.info if total < ROUND_TARGET_S and self.status in ("ok", "disabled") else log.warning
        emit("monitor_round_timing %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def run_monitor_round():
    """执行一轮监控，失败及提前返回也记录耗时。"""
    timing = _RoundTiming()
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        _run_monitor_round(timing)
    except (Exception, KeyboardInterrupt, SystemExit):
        timing.status = "error"
        raise
    finally:
        timing.finish(stamp)


def _run_monitor_round(timing):
    from jobs.market_monitor_common import load_crawler_settings
    settings = load_crawler_settings()
    if not settings.get("target_refresh_enabled", True):
        timing.status = "disabled"
        log.info("标的刷新被设置关闭，跳过本轮监控。")
        return

    round_dt = datetime.now()
    round_time = round_dt.strftime("%H:%M")
    log.info(f"=== 开始监控轮次 {round_time} ===")
    news_items = _NEWS_CACHE.get(enabled=settings.get("news_refresh_enabled", True),
        max_age_seconds=max(1, int(settings.get("news_frequency_minutes", 10)))*60)

    config = load_config()
    sector_mapping = load_sector_cache_mapping()
    try:
        from db.account_ledger import AccountLedger, REAL_ACCOUNT
        ledger = AccountLedger()
        ledger.ensure_initialized(config)
        account_stocks = ledger.stocks_for_committee_input(config, account=REAL_ACCOUNT)
        config = _sync_config_account_fields(config, account_stocks)
        configured = {s["symbol"] for s in config.get("holdings", [])+config.get("watchlist", [])}
        real_by_symbol = {h["symbol"]: h for h in ledger.list_holdings(REAL_ACCOUNT)}
        orphaned = []
        for h in list(real_by_symbol.values())+ledger.list_holdings("committee"):
            if _safe_num(h.get("units")) <= 0 or h["symbol"] in configured:
                continue
            real = real_by_symbol.get(h["symbol"], {})
            units = _safe_num(real.get("units"))
            cost = _safe_num(real.get("avg_cost"))
            orphaned.append({**h, "units": units, "cost": cost,
                             "position_pct": units*cost/max(_safe_num(config.get("total_assets")), 1)*100})
            configured.add(h["symbol"])
        if orphaned:
            config["holdings"] = list(config.get("holdings", []))+orphaned
    except Exception as e:
        ledger = None
        log.warning(f"双账户账本初始化/读取失败，回退配置持仓: {e}")

    config = _with_sector_cache(config, sector_mapping)
    holdings = config.get("holdings", [])
    watchlist = config.get("watchlist", [])
    total_assets = config["total_assets"]
    cash = config["cash"]
    t2_pending_cash = float(config.get("t2_pending_cash", 0) or 0)

    shadow_stocks = []
    shadow_cash = cash
    shadow_available_cash = cash
    shadow_t2_pending = t2_pending_cash

    if ledger is not None:
        try:
            real_summary = ledger.account_summary("real")
            cash = float(real_summary.get("cash_cny", cash))
            t2_pending_cash = float(real_summary.get("t2_pending_cash_cny", t2_pending_cash) or 0)
        except Exception:
            pass
        try:
            shadow_stocks = ledger.stocks_for_committee_input(config, account="committee")
            shadow_stocks = apply_sector_cache_to_stocks(shadow_stocks, sector_mapping)
            committee_summary = ledger.account_summary("committee")
            shadow_cash = float(committee_summary.get("cash_cny", cash))
            shadow_available_cash = shadow_cash
            shadow_t2_pending = float(committee_summary.get("t2_pending_cash_cny", 0) or 0)
        except Exception as e:
            log.warning(f"获取影子账户持仓/现金失败: {e}")

    all_stocks = holdings + watchlist
    all_symbols = [s["symbol"] for s in all_stocks]
    entry_exit_state_before_round = load_entry_exit_alert_state()
    timing.enter("a_factor")
    round_histories: Dict[str, Any] = {}
    try:
        try:
            behavioral_factors = build_behavioral_factor_context(all_stocks, histories_cache=round_histories)
        except TypeError:
            behavioral_factors = build_behavioral_factor_context(all_stocks)
        log.info(f"A股行为因子横截面已更新: {len(behavioral_factors)} 只")
    except Exception as e:
        behavioral_factors = {}
        log.warning(f"A股行为因子横截面不可用，委员会将使用兼容降级模型: {e}")
    timing.enter("hk_factor")
    try:
        hk_spatio_factors = build_hk_spatio_factor_context(all_stocks)
        log.info(f"港股时空动量横截面已更新: {len(hk_spatio_factors)} 只")
    except Exception as e:
        hk_spatio_factors = {}
        log.warning(f"港股时空动量横截面不可用，港股委员会将暂停交易: {e}")

    timing.enter("quotes")
    # 1. 拉取行情
    log.info(f"拉取 {len(all_symbols)} 只标的最新行情...")
    prices = fetch_sina_prices(all_symbols)
    log.info(f"获取到 {len(prices)} 只标的价格")
    timing.enter("account_plan")
    from services.ashare_allocation import (
        ROUTE_B_MEMBERSHIP_POLICY,
        active_model_key,
        enabled as portfolio_enabled,
        is_ashare,
        prepare_account_plan,
        preview_active_decision,
        shadow_model_key,
    )
    use_portfolio = portfolio_enabled(config)
    primary_model = active_model_key(config)
    portfolio_errors = {}
    real_plan = None
    if use_portfolio:
        exits = set()
        for account in ("real", "committee"):
            try:
                if ledger is None:
                    raise RuntimeError("account_ledger_unavailable")
                account_summary = ledger.account_summary(account)
                account_holdings = ledger.list_holdings(account)
                missing = [h["symbol"] for h in account_holdings if _safe_num(h.get("units")) > 0 and h["symbol"] not in prices]
                if missing:
                    prices.update(fetch_sina_prices(missing))
                plan = prepare_account_plan(account=account, holdings=account_holdings,
                    trades=ledger.list_trades(account, limit=100000),
                    cash=account_summary.get("cash_cny", 0),
                    pending_cash=account_summary.get("t2_pending_cash_cny", 0),
                    prices=prices, factors=behavioral_factors,
                    trading_mode=config.get("trading_mode", DEFAULT_TRADING_MODE),
                    model_key=primary_model)
                if account == "real":
                    real_plan = plan
                exits.update(s for s, o in (plan or {}).get("orders", {}).items()
                             if not o.get("selected") and o.get("remaining_units", 0) < 0)
            except Exception as exc:
                log.warning("A股组合计划暂停 %s: %s", account, type(exc).__name__)
                portfolio_errors[account] = {"model": primary_model,
                    "verdict": "WAIT", "units": 0, "alloc_cny": 0, "reason": "portfolio_plan_unavailable"}
        # Release existing positions before using their actual cash for entries.
        all_stocks = sorted(all_stocks, key=lambda s: s["symbol"] not in exits)
    timing.enter("price_sentinel")
    price_sentinel: Dict[str, Dict[str, Any]] = {}
    try:
        from jobs.market_price_sentinel import IntradayPriceSentinel

        sentinel = IntradayPriceSentinel()
        try:
            price_sentinel = sentinel.evaluate_round(prices, all_stocks, now=datetime.now())
        finally:
            sentinel.close()
        triggered = [symbol for symbol, item in price_sentinel.items() if item.get("triggered")]
        if triggered:
            log.warning(f"经验分位数价格哨兵触发 {len(triggered)} 只标的；交由本轮 Python 委员会复核")
    except Exception as e:
        log.warning(f"盘中价格哨兵不可用，本轮继续常规委员会: {e}")

    timing.enter("parallel_prepare")
    batch = prepare_round(all_stocks, behavioral_factors, round_histories,
                          primary_model if use_portfolio else None)
    timing.batch = batch
    timing.counts.update(symbols=len(all_stocks), workers=WORKERS if batch else 0,
                         parallel_ready=len(batch.ready) if batch else 0,
                         parallel_used=0, repairs_saved=0)

    # 2. 逐只跑委员会。先核对最新报价，保持清仓优先和原有账户顺序。
    timing.enter("ordered_symbols")
    results = []
    sleep_seconds = 0.0
    for stock in all_stocks:
        symbol_start = time.perf_counter()
        used_before = batch.used if batch else 0
        sym = stock["symbol"]
        _refresh_stale_prices(prices, [sym])
        price_info = prices.get(sym)

        if not price_info or price_info["price"] <= 0:
            log.warning(f"{sym} 行情缺失，跳过")
            results.append({"success": False, "symbol": sym, "name": stock["name"],
                            "error": "行情缺失"})
            continue

        # 构建 holdings（排除当前标的）
        other_holdings = build_holdings_list(holdings, sym)

        # 构建新闻摘要文本
        news_text = ""
        if news_items:
            try:
                from services.news_sources.domestic_hot_news import format_sector_brief
                news_text = format_sector_brief(news_items, max_items=8)
            except Exception:
                lines = []
                for item in news_items[:8]:
                    title = item.title[:100] if item.title else ""
                    if title:
                        lines.append(f"- [{item.src_name}] {title}")
                news_text = "\n".join(lines)
        sentinel_status = price_sentinel.get(sym) or {}
        if sentinel_status.get("committee_review_required"):
            direction_label = "向上" if sentinel_status.get("direction") == "up" else "向下"
            sentinel_brief = (
                f"[盘中经验分位数哨兵] {direction_label}异常："
                f"10分钟收益 {sentinel_status.get('current_return_pct', 0):+.2f}%，"
                f"板块残差 {sentinel_status.get('residual_return_pct', 0):+.2f}%，"
                f"样本 n={sentinel_status.get('sample_count', 0)}，"
                f"仅要求委员会复核，不构成机械下单条件。"
            )
            news_text = f"{news_text}\n{sentinel_brief}".strip()

        # Get shadow stock details
        shadow_stock = next((s for s in shadow_stocks if s["symbol"] == sym), None)
        shadow_pos_pct = shadow_stock.get("position_pct", 0) if shadow_stock else 0.0
        shadow_cost = shadow_stock.get("cost", 0) if shadow_stock else 0.0
        shadow_other_holdings = build_holdings_list(shadow_stocks, sym) if shadow_stocks else []

        analysis_id = (
            ledger.new_analysis_id(sym, "monitor")
            if ledger is not None
            else f"monitor:{sym}:{round_dt.isoformat(timespec='microseconds')}"
        )
        committee_start = time.perf_counter()
        result = call_committee(
            round_analysis=batch,
            symbol=sym,
            name=stock["name"],
            market=stock.get("market", "a"),
            position_pct=stock.get("position_pct", 0),
            cost=stock.get("cost", 0),
            current_price=price_info["price"],
            total_assets=total_assets,
            cash=cash,
            all_holdings=other_holdings,
            target_position_pct=stock.get("target_position_pct", stock.get("target_pct")),
            t2_pending=t2_pending_cash,
            news_brief=news_text,
            sector=stock.get("sector", ""),
            industry=stock.get("industry", ""),
            fundamentals=stock.get("fundamentals", {}),
            optimizer_review_enabled=config.get("optimizer_review_enabled", True),
            shadow_position_pct=shadow_pos_pct,
            shadow_cost=shadow_cost,
            shadow_cash=shadow_cash,
            shadow_holdings=shadow_other_holdings,
            shadow_available_cash=shadow_available_cash,
            shadow_t2_pending=shadow_t2_pending,
            behavioral_factor=behavioral_factors.get(str(sym).upper()),
            hk_spatio_factor=hk_spatio_factors.get(normalize_hk_symbol(sym)),
            price_info=price_info,
            portfolio_decision=(portfolio_errors.get("real") or preview_active_decision(
                sym, account="real", price_info=price_info, ledger=ledger, model_key=primary_model)
                if use_portfolio and is_ashare(stock) else None),
            shadow_portfolio_decision=(portfolio_errors.get("committee") or preview_active_decision(
                sym, account="committee", price_info=price_info, ledger=ledger, model_key=primary_model)
                if use_portfolio and is_ashare(stock) else None),
        )
        committee_end = time.perf_counter()
        if isinstance(result, dict):
            result["price_sentinel"] = sentinel_status
        if result and result.get("success"):
            result.setdefault("symbol", sym)
            result.setdefault("name", stock["name"])
            # 兜底 market：委员会响应理应回传 market，但若某生产端/旧响应漏了，
            # 用 config 里该标的的 market 补上，避免 _is_limit_up_buy_blocked 退化成 "a"
            # 把港股/美股误判 A 股涨停。
            result.setdefault("market", stock.get("market", "a"))
            result.setdefault("sector", stock.get("sector", ""))
            result.setdefault("industry", stock.get("industry", ""))
            result["analysis_id"] = analysis_id
            if result.get("portfolio_optimizer"):
                _refresh_stale_prices(prices, [sym])
                price_info = prices[sym]
                _recheck_portfolio_result(result, price_info=price_info, ledger=ledger,
                    is_holding=_safe_num(stock.get("units")) > 0 or _safe_num(stock.get("position_pct")) > 0,
                    expected_model=primary_model)
            result = apply_repeated_trade_guard(
                result,
                stock=stock,
                current_price=price_info["price"],
                ledger=ledger,
                entry_exit_state=entry_exit_state_before_round,
                account="real",
            )
            # 涨停追高护栏必须在下单前：改写 verdict→HOLD，使 apply_committee_result
            # 真正拦下影子买单（仅在 select_optimal_actionable_alerts 抑制提醒不够）。
            result = apply_limit_up_guard(result, price_info=price_info)
            if ledger is not None and not result.get("portfolio_optimizer"):
                try:
                    ledger.record_decision(
                        result,
                        account="real",
                        analysis_id=analysis_id,
                        trade_date=round_dt.date().isoformat(),
                    )
                except Exception as e:
                    log.warning(f"真实账户决策记录失败 {sym}: {e}")

            # Apply shadow result to ledger if available
            shadow_res = result.get("shadow_result")
            if shadow_res and shadow_res.get("success"):
                shadow_res.setdefault("symbol", sym)
                shadow_res.setdefault("name", stock["name"])
                shadow_res.setdefault("market", stock.get("market", "a"))
                _recheck_portfolio_result(shadow_res, price_info=price_info, ledger=ledger,
                    is_holding=shadow_pos_pct > 0, account="committee", expected_model=primary_model)

                # Apply guards to shadow result
                shadow_res = apply_repeated_trade_guard(
                    shadow_res,
                    stock=shadow_stock or stock,
                    current_price=price_info["price"],
                    ledger=ledger,
                    entry_exit_state={},
                    account="committee",
                )
                shadow_res = apply_limit_up_guard(shadow_res, price_info=price_info)
                shadow_res["price_info"] = price_info
                result["shadow_result"] = shadow_res

                if ledger is not None:
                    try:
                        ledger.record_decision(
                            shadow_res,
                            account="committee",
                            analysis_id=analysis_id,
                            trade_date=round_dt.date().isoformat(),
                        )
                        from services.ashare_allocation import _clock, _local
                        market_open = not shadow_res.get("portfolio_optimizer") or _clock(_local())[2]
                        trade = ledger.apply_committee_result(shadow_res, price=price_info["price"]) if market_open else None
                        if trade:
                            log.info(
                                f"影子账户执行 {trade.direction} {trade.symbol} "
                                f"{trade.units:.0f}股 @{trade.price:.2f}"
                            )
                        elif shadow_res.get("execution_blocked"):
                            log.info(
                                f"影子执行保护: {sym} {stock['name']} "
                                f"{shadow_res.get('optimizer_verdict_before_guard')} "
                                f"alloc=¥{shadow_res.get('optimizer_alloc_cny_before_guard', 0):,.0f} -> HOLD"
                            )
                    except Exception as e:
                        log.warning(f"影子账户执行委员会建议失败 {sym}: {e}")
            else:
                log.warning(f"影子账户委员会评估未返回或失败，跳过影子交易执行: {sym}")
        results.append(result)

        # 打印简要结果
        if result.get("success"):
            v = result["verdict"]
            conf = result["confidence"]
            alloc = result.get("suggested_alloc_cny", 0)
            log.info(f"  {sym} {stock['name']}: {v} (conf={conf:.2f}, alloc=¥{alloc:,.0f})")
        else:
            log.warning(f"  {sym} {stock['name']}: 分析失败 - {result.get('error', 'unknown')}")

        pause_start = time.perf_counter()
        log.info("monitor_symbol_timing symbol=%s parallel=%d inputs_s=%.3f committee_s=%.3f guards_s=%.3f",
                 sym, int(bool(batch and batch.used > used_before)), committee_start - symbol_start,
                 committee_end - committee_start, pause_start - committee_end)
        # 避免过快连续请求
        time.sleep(1)
        sleep_seconds += time.perf_counter() - pause_start

    timing.counts.update(ordered_sleep_s=round(sleep_seconds, 3),
                         failed_symbols=sum(not (r or {}).get("success") for r in results))
    timing.enter("final_recheck")
    # Early symbols may have aged while later symbols were analysed.
    try:
        latest_config = load_config()
        if isinstance(latest_config, dict) and latest_config:
            latest_use_portfolio = portfolio_enabled(latest_config)
            latest_primary_model = active_model_key(latest_config)
        else:
            latest_config = config
            latest_use_portfolio = use_portfolio
            latest_primary_model = primary_model
    except Exception:
        latest_config = config
        latest_use_portfolio = use_portfolio
        latest_primary_model = primary_model
    recheck_expected_model = latest_primary_model if latest_use_portfolio else "__portfolio_disabled__"

    portfolio_results = [r for r in results if r.get("portfolio_optimizer") and r.get("success")]
    _refresh_stale_prices(prices, [r["symbol"] for r in portfolio_results])
    stocks_by_symbol = {s["symbol"]: s for s in all_stocks}
    for result in portfolio_results:
        sym = result["symbol"]
        stock = stocks_by_symbol[sym]
        _recheck_portfolio_result(result, price_info=prices.get(sym) or {}, ledger=ledger,
            is_holding=_safe_num(stock.get("units")) > 0 or _safe_num(stock.get("position_pct")) > 0,
            expected_model=recheck_expected_model)
        result.update(apply_limit_up_guard(result, price_info=prices.get(sym) or {}))
        if ledger is not None:
            try:
                ledger.record_decision(result, account="real", analysis_id=result.get("analysis_id"),
                                       trade_date=datetime.now().date().isoformat())
            except Exception as exc:
                log.warning("真实账户决策记录失败 %s: %s", sym, type(exc).__name__)
    config = latest_config
    use_portfolio = latest_use_portfolio
    primary_model = latest_primary_model

    timing.enter("alert_selection")
    # 3. 组合级提醒优化：现金预算 + 交易约束 + LLM/点位质量
    cash_refresh_failed = False
    if ledger is not None:
        try:
            fresh_summary = ledger.account_summary("real")
            if not isinstance(fresh_summary, dict) or fresh_summary.get("cash_cny") is None:
                raise RuntimeError("invalid_account_summary")
            cash = float(fresh_summary.get("cash_cny", cash))
            t2_pending_cash = float(fresh_summary.get("t2_pending_cash_cny", t2_pending_cash) or 0)
            fresh_holdings = ledger.list_holdings("real")
            if not isinstance(fresh_holdings, list):
                raise RuntimeError("invalid_holdings_list")
            fresh_by_symbol = {
                str(h.get("symbol") or "").upper(): h
                for h in fresh_holdings
                if isinstance(h, dict) and h.get("symbol")
            }
            updated_stocks = []
            for s in all_stocks:
                if str(s.get("market") or "a").lower() == "a":
                    sym_u = str(s.get("symbol") or "").upper()
                    fh = fresh_by_symbol.get(sym_u)
                    new_units = _safe_num(fh.get("units")) if fh else 0.0
                    if new_units > 0:
                        new_cost = _safe_num(fh.get("avg_cost") or fh.get("cost_basis") or fh.get("cost") or s.get("cost"))
                        new_pos_pct = round((new_units * new_cost) / total_assets * 100.0, 2) if total_assets > 0 else 0.0
                    else:
                        new_units = 0.0
                        new_pos_pct = 0.0
                        new_cost = 0.0
                    updated_stocks.append({**s, "units": new_units, "position_pct": new_pos_pct, "cost": new_cost})
                else:
                    updated_stocks.append(s)
            all_stocks = updated_stocks
        except Exception as exc:
            cash_refresh_failed = True
            log.warning("组合筛选前刷新账本余额失败，本轮暂停新增买入提醒: %s", type(exc).__name__)
    trading_mode = normalize_trading_mode(config.get("trading_mode", DEFAULT_TRADING_MODE))
    action_email_enabled = _config_bool(config.get("monitor_action_email_enabled"), True)
    same_day_buys = _same_day_bought_units_by_symbol(
        ledger,
        account="real",
        trade_date=round_dt.date().isoformat(),
    )
    recent_real_trades = _recent_real_trades_by_symbol(
        ledger,
        account="real",
        trade_date=round_dt.date().isoformat(),
    )
    actionable, suppressed_alerts = select_optimal_actionable_alerts(
        results=results,
        prices=prices,
        cash=0.0 if cash_refresh_failed else cash,
        stocks=all_stocks,
        entry_exit_state=entry_exit_state_before_round,
        max_alerts=int(config.get("max_action_alerts", 4) or 4),
        portfolio_value=total_assets,
        max_single_position_pct=float(config.get("max_single_position_pct", 25.0) or 25.0),
        max_sector_position_pct=float(config.get("max_sector_position_pct", 35.0) or 35.0),
        trading_mode=trading_mode,
        same_day_bought_units_by_symbol=same_day_buys,
        recent_real_trades_by_symbol=recent_real_trades,
        buy_cash_limit=0.0 if cash_refresh_failed else None,
    )

    real_holding_symbols = {
        str(h.get("symbol", "")).upper()
        for h in all_stocks
        if h.get("symbol") and (_safe_num(h.get("position_pct")) > 0 or _safe_num(h.get("units")) > 0)
    }

    entry_exit_alerts, entry_exit_watch = update_entry_exit_alert_state(
        results=results,
        prices=prices,
        holding_symbols=real_holding_symbols,
        stocks=all_stocks,
    )

    timing.enter("publish")
    window_snapshot = build_monitor_window_snapshot(
        round_time=round_time,
        results=results,
        actionable=actionable,
        prices=prices,
        stocks=all_stocks,
        entry_exit_watch=entry_exit_watch,
        entry_exit_alerts=entry_exit_alerts,
        suppressed_alerts=suppressed_alerts,
        cash=cash,
        total_assets=total_assets,
        t2_pending_cash=t2_pending_cash,
        trading_mode=trading_mode,
        monitor_action_email_enabled=action_email_enabled,
    )
    if use_portfolio:
        window_snapshot["allocation_model"] = primary_model
    write_monitor_window_snapshot(window_snapshot)

    # 4. 写报告
    write_report(
        round_time,
        results,
        actionable,
        prices,
        news_items,
        entry_exit_watch=entry_exit_watch,
        entry_exit_alerts=entry_exit_alerts,
        suppressed_alerts=suppressed_alerts,
    )
    if ledger is not None:
        try:
            from db.account_ledger import prices_from_sina_result
            pnl_rows = ledger.snapshot_daily_pnl(prices=prices_from_sina_result(prices))
            for row in pnl_rows:
                log.info(
                    f"账户PnL {row['account']}: total={row['total_value_cny']:,.0f}, "
                    f"day={row['day_pnl_cny']}, pnl={row['total_pnl_pct']:+.2f}%"
                )
        except Exception as e:
            log.warning(f"双账户收盘/PnL快照失败: {e}")

    timing.enter("p7")
    # 4.5 隔离 P7 4周影子运行与自动复核对比（绝不改动实盘账户）
    try:
        from services.shadow_p7_tracker import invalidate_shadow_tracker_if_model_changed
        invalidate_shadow_tracker_if_model_changed(
            primary_model=primary_model if use_portfolio else "__portfolio_disabled__",
            shadow_model=shadow_model_key(config),
            now=datetime.now(),
        )
    except Exception:
        pass
    if (
        use_portfolio
        and ledger is not None
        and shadow_model_key(config)
        and primary_model != shadow_model_key(config)
        and not (real_plan is None and "real" not in portfolio_errors)
    ):
        try:
            from services.shadow_p7_tracker import load_shadow_holding_symbols, run_shadow_p7_round
            real_summary_now = ledger.account_summary("real")
            real_holdings_now = ledger.list_holdings("real")
            real_trades_now = ledger.list_trades("real", limit=100000)
            shadow_prices = dict(prices)
            shadow_held_syms = load_shadow_holding_symbols()
            missing_shadow_syms = [
                s for s in shadow_held_syms
                if s not in shadow_prices or _safe_num((shadow_prices.get(s) or {}).get("price")) <= 0
            ]
            if missing_shadow_syms:
                try:
                    fetched_shadow = fetch_sina_prices(missing_shadow_syms)
                    if isinstance(fetched_shadow, dict):
                        shadow_prices.update(fetched_shadow)
                except Exception as exc:  # noqa: BLE001
                    log.warning("补充影子P7独有持仓报价失败 %s: %s", missing_shadow_syms, type(exc).__name__)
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
            shadow_status = run_shadow_p7_round(
                config=config,
                prices=shadow_prices,
                all_stocks=all_stocks,
                real_holdings=real_holdings_now,
                real_cash=float(real_summary_now.get("cash_cny", cash) or 0.0),
                real_pending_cash=float(real_summary_now.get("t2_pending_cash_cny", t2_pending_cash) or 0.0),
                real_trades=real_trades_now,
                real_actionable=actionable,
                real_plan=real_plan,
                now=datetime.now(),
                notify_fn=send_windows_toast,
                prefetched_histories=round_histories or None,
                entry_gates_by_symbol=entry_gates_,
                gate_contexts_by_symbol=gate_contexts_ or None,
            )
            if shadow_status.get("enabled"):
                log.info(
                    "影子P7对照 [%s]: 周期 %s/%s, B=%.0f vs P7=%.0f, 差异=%s",
                    shadow_status.get("iso_week"),
                    shadow_status.get("completed_cycles"),
                    shadow_status.get("target_cycles"),
                    shadow_status.get("live_equity", 0),
                    shadow_status.get("shadow_equity", 0),
                    shadow_status.get("operation_diff_count"),
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("影子P7对照轮次跳过: %s: %s", type(exc).__name__, exc)

    # 5. 通知
    timing.enter("notify")
    if actionable and action_email_enabled:
        try:
            send_action_required_email(
                round_time=round_time,
                actionable=actionable,
                prices=prices,
                stocks=all_stocks,
                now=round_dt,
            )
        except Exception as e:  # noqa: BLE001
            log.warning(f"执行提醒邮件发送失败: {type(e).__name__}: {e}")
    elif actionable:
        log.info("执行提醒邮件已由桌面开关关闭。")

    if not MONITOR_POPUPS_ENABLED:
        log.info("稳定监控窗口模式：跳过弹框。设置 INVEST_MONITOR_POPUPS=1 可恢复弹框。")
        if actionable:
            log.info(f"需要操作 {len(actionable)} 只标的，已写入 {LATEST_WINDOW_PATH}")
        return

    # - 整点/半点/尾盘：允许综合摘要（可含新闻）
    # - 其他交易时间：只有真正需要操作时才弹综合摘要；新闻刷新本身不弹窗
    # - 买卖点连续触发：始终单独弹窗
    import re as _re
    scheduled_summary = is_scheduled_monitor_popup_time(round_dt)
    if should_send_monitor_summary_popup(now=round_dt, actionable=actionable):
        toast_lines = []

        # 新闻源摘要只在整点/半点/尾盘综合摘要中展示，交易日新闻刷新本身不触发弹窗。
        if scheduled_summary and news_items:
            toast_lines.append("── 📰 新闻 ──")
            for item in news_items[:3]:
                title = item.title[:60] if item.title else ""
                if title:
                    toast_lines.append(f"  [{item.src_name}] {title}")
                    sectors = (item.raw_meta or {}).get("sectors", [])
                    if sectors:
                        leaders = sectors[0].get("leaders", [])
                        leader = leaders[0] if leaders else {}
                        if leader.get("name"):
                            toast_lines.append(
                                f"    {sectors[0].get('sector')} → {leader.get('name')}({leader.get('symbol')})"
                            )

        # actionable 标的
        if actionable:
            toast_lines.append("── ⚠️ 需操作 ──")
            for a in actionable[:4]:
                # 入场出场点
                ee = a.get("entry_exit_points", {}) or {}
                buy = ee.get("buy_pullback_price") or ee.get("buy_breakout_price")
                sl_p = ee.get("stop_loss_price")
                tp_p = ee.get("take_profit_price")
                exit_p = ee.get("trim_price")
                rr = ee.get("reward_risk_ratio", 0)

                # LLM审核
                review = a.get("optimizer_review", "") or ""
                rl = _re.search(r"ONE_LINE:\s*(.+)", review) if _re else None
                comment = rl.group(1)[:60] if rl else ""

                # 手数（买卖都按最小交易单位估算）
                alloc = a.get("suggested_alloc_cny", 0)
                sym = a.get("symbol", "")
                price = prices.get(sym, {}).get("price", 1)
                stock_cfg = next((s for s in all_stocks if s.get("symbol") == sym), {})
                lot = int(stock_cfg.get("min_lot_size") or 100)
                hands = int(abs(alloc) / (price * lot)) if price > 0 and abs(alloc) > 0 and lot > 0 else 0
                hands_str = f" {hands}手" if hands > 0 else ""

                current_shares = 0
                if price > 0:
                    current_shares = int(
                        stock_cfg.get("position_pct", 0) / 100 * config["total_assets"] / price
                    )
                current_hands = int(current_shares / lot) if lot > 0 else 0
                remain_hands = max(0, current_hands - hands) if alloc < 0 else current_hands
                remain_str = f" ->剩{remain_hands}手" if alloc < 0 and current_hands > 0 else ""

                v_map = {"ACCUMULATE": "🟢↑买", "BUY": "🟢↑买", "TRIM": "🔴↓卖", "SELL": "🔴↓卖"}
                v_icon = v_map.get(a['verdict'], a['verdict'])

                parts = [f"  {v_icon} {a['name']}{hands_str}{remain_str} ¥{alloc:,.0f}"]
                if buy: parts.append(f"买¥{buy:.2f}")
                if sl_p: parts.append(f"损¥{sl_p:.2f}")
                if tp_p: parts.append(f"盈¥{tp_p:.2f}")
                if exit_p: parts.append(f"出¥{exit_p:.2f}")
                if rr: parts.append(f"R{rr:.1f}")
                parts.append(f"(c={a['confidence']:.2f})")
                toast_lines.append(" ".join(parts))
                if comment:
                    toast_lines.append(f"    💬 {comment}")
        else:
            toast_lines.append("── ✅ 无需操作 ──")

        toast_body = "\n".join(toast_lines[:25])  # 最多25行
        send_windows_toast(
            f"📊 {round_time} 监控 ({len(actionable)}只需操作)",
            toast_body
        )
    else:
        log.info("跳过综合弹窗：非整点/半点/尾盘，且无交易操作提醒")
    if entry_exit_alerts:
        send_windows_toast(
            f"🚨 买卖点连续触发 ({len(entry_exit_alerts)}只)",
            format_entry_exit_alert_body(entry_exit_alerts),
        )
        log.info(f"🚨 买卖点连续触发: {len(entry_exit_alerts)} 只标的")
    if actionable:
        log.info(f"⚠️ 需要操作: {len(actionable)} 只标的")
    else:
        log.info("✅ 本轮无需操作")


def main():
    """主入口：循环执行监控"""
    log.info("=== OpenInvest 盘中监控启动 ===")
    log.info("路线B同轮因子复用 workers=%d prepare_timeout_s=%d target_s=%d timing=monitor_round_timing",
             WORKERS, PREPARE_TIMEOUT_S, ROUND_TARGET_S)
    from core.transaction_cost_portfolio import ROUTE_B_MODEL_KEY
    from services.ashare_allocation import (
        MEMBERSHIP_POLICY,
        ROUTE_B_MEMBERSHIP_POLICY,
        active_model_key,
        enabled,
        shadow_model_key,
    )
    current_model = active_model_key()
    current_policy = ROUTE_B_MEMBERSHIP_POLICY if current_model == ROUTE_B_MODEL_KEY else MEMBERSHIP_POLICY
    log.info(
        "A股仓位引擎: %s (shadow=%s)",
        f"{current_model} / {current_policy}" if enabled() else "legacy",
        shadow_model_key() or "off",
    )
    log.info(f"交易时间: {TRADING_START}-{LUNCH_START}, {LUNCH_END}-{TRADING_END}, 间隔: {INTERVAL_MINUTES}分钟")
    from jobs.market_monitor_common import load_crawler_settings
    news_interval = max(1, int(load_crawler_settings().get("news_frequency_minutes", 10)))
    log.info("新闻后台刷新最短间隔: %s分钟，已有任务运行时跳过", news_interval)
    log.info("委员会分析: 直接 Python 调用（无需后端端口）")

    # 交易时段启动时立即执行一轮；主循环随后必须等待下一个间隔，
    # 不能再把同一次启动误判为“刚开盘”而连续执行第二轮。
    started_in_trading = is_trading_time()
    if started_in_trading:
        log.info("当前在交易时段，立即执行首轮...")
        try:
            run_monitor_round()
        except Exception as e:
            log.exception(f"首轮执行失败: {e}")
    else:
        log.info("当前非交易时段，等待开盘...")

    # 主循环
    just_entered_trading = not started_in_trading
    while True:
        try:
            if not is_trading_time():
                just_entered_trading = True
                # 非交易时段，每分钟检查一次
                now = datetime.now()
                if now.weekday() >= 5:
                    # 周末，等到周一
                    days_to_monday = 7 - now.weekday()
                    log.info(f"周末，等待 {days_to_monday} 天到周一...")
                    time.sleep(3600)
                else:
                    log.info(f"非交易时段 ({now.strftime('%H:%M')})，等待中...")
                    time.sleep(60)
                continue

            # 交易时段：刚开盘先跑一轮，之后等待到下一个监控间隔节点
            if just_entered_trading:
                just_entered_trading = False
                log.info("开盘首轮，立即执行...")
            else:
                wait_until_next_round()
            run_monitor_round()

        except KeyboardInterrupt:
            log.info("用户中断，退出监控")
            break
        except Exception as e:
            log.exception(f"监控轮次异常: {e}")
            time.sleep(60)


if __name__ == "__main__":
    main()
