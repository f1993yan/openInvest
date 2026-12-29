"""akshare 数据层 — 替代 yfinance，使用国内数据源

提供与 exchange_fee.py 兼容的接口：
- get_history_data(symbol, period, as_of_date=None) → pd.DataFrame
- get_macro_data() → str（格式化宏观指标文本）
- get_macro_snapshot() → dict（结构化宏观快照，供 agents/tools.py 用）

信息源：akshare（东方财富/新浪财经/同花顺等国内数据源聚合）

设计原则：
- 返回 DataFrame 列名与现有 market_metrics.py 兼容（Open/High/Low/Close/Volume）
- 接口签名与 exchange_fee.py 一致，上层 committee_runner 零改动
- 所有网络异常 graceful 降级为空 DataFrame，不阻断主流程
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
from db.market_store import MarketStore

log = logging.getLogger(__name__)
_STORE = MarketStore()
_CACHE_MAX_STALE_DAYS = int(os.getenv("INVEST_AKSHARE_HISTORY_CACHE_STALE_DAYS", "3"))
_SPLICE_MIN_OVERLAP = int(os.getenv("INVEST_ADJUSTMENT_SPLICE_MIN_OVERLAP", "8"))
_SPLICE_MIN_SHIFT_BPS = float(os.getenv("INVEST_ADJUSTMENT_SPLICE_MIN_SHIFT_BPS", "10"))
os.environ.setdefault("TQDM_DISABLE", "1")
RUNNING_ON_PHONE = os.getenv("INVEST_RUNNING_ON_PHONE") == "1"

# ==========================================
# 内部：akshare 行情拉取
# ==========================================


def _parse_period_to_start(period: str) -> str:
    """把 yfinance 风格的 period 转成 YYYYMMDD 起始日期"""
    days_map = {
        "1d": 1, "5d": 7, "1mo": 30, "3mo": 90,
        "6mo": 180, "1y": 365, "2y": 730,
    }
    days = days_map.get(period, 365)
    return (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")


def _period_to_days(period: str) -> int:
    days_map = {
        "1d": 1, "5d": 7, "1mo": 30, "3mo": 90,
        "6mo": 180, "1y": 365, "2y": 730,
    }
    return days_map.get(period, 365)


def _apply_period_filter(df: pd.DataFrame, period: str) -> pd.DataFrame:
    if df.empty:
        return df
    start_dt = pd.to_datetime(_parse_period_to_start(period))
    return df[df.index >= start_dt]


def _apply_cutoff(df: pd.DataFrame, as_of_date: Optional[str]) -> pd.DataFrame:
    if not as_of_date or df.empty:
        return df
    try:
        cutoff = pd.to_datetime(as_of_date)
        return df[df.index < cutoff]
    except Exception:
        return df


def _cache_is_fresh(df: pd.DataFrame) -> bool:
    """Daily OHLC cache freshness.

    Akshare daily bars do not need to be refreshed every 30-minute monitor round.
    A small calendar-day tolerance handles weekends and holidays while still
    letting the cache refresh after a real stale gap.
    """
    if df.empty:
        return False
    if len(df) < 150:  # 缓存行数不够计算MA120等中长期指标，需要重新拉全量
        return False
    try:
        latest = pd.to_datetime(df.index[-1]).date()
        age_days = (datetime.now().date() - latest).days
        return age_days <= _CACHE_MAX_STALE_DAYS
    except Exception:
        return False


def _cache_rows(df: pd.DataFrame) -> list[tuple[str, float, Optional[float], Optional[float], Optional[float]]]:
    rows = []
    for idx, row in df.iterrows():
        close = row.get("Close")
        if pd.isna(close):
            continue
        rows.append(
            (
                pd.to_datetime(idx).strftime("%Y-%m-%d"),
                float(close),
                None if pd.isna(row.get("High")) else float(row.get("High")),
                None if pd.isna(row.get("Low")) else float(row.get("Low")),
                None if pd.isna(row.get("Volume")) else float(row.get("Volume")),
            )
        )
    return rows


def _save_to_cache(
    symbol: str,
    df: pd.DataFrame,
    source: str = "akshare",
    *,
    replace: bool = False,
) -> None:
    if df.empty:
        return
    if replace:
        _STORE.replace_generic_history(symbol, _cache_rows(df), source=source)
        return
    for idx, row in df.iterrows():
        try:
            close = row.get("Close")
            if pd.isna(close):
                continue
            _STORE.save_generic_price(
                symbol,
                pd.to_datetime(idx).strftime("%Y-%m-%d"),
                float(close),
                source=source,
                high=None if pd.isna(row.get("High")) else float(row.get("High")),
                low=None if pd.isna(row.get("Low")) else float(row.get("Low")),
                volume=None if pd.isna(row.get("Volume")) else float(row.get("Volume")),
            )
        except Exception as e:  # noqa: BLE001
            log.debug(f"akshare cache save skip {symbol}: {e}")


def adjustment_splice_diagnostics(
    cached: pd.DataFrame,
    fresh: pd.DataFrame,
    *,
    min_overlap: int = _SPLICE_MIN_OVERLAP,
    min_shift_bps: float = _SPLICE_MIN_SHIFT_BPS,
) -> Dict[str, Any]:
    """Detect a uniform forward-adjustment basis shift on overlapping bars.

    For overlap day ``j`` we evaluate ``d_j = log(new_close_j / old_close_j)``.
    The median is the robust level shift and MAD estimates provider noise.  A
    splice is accepted only when the shift exceeds both an economic floor and
    six robust standard errors, with at least 80% of overlap residuals inside
    a three-sigma band around that shift.
    """
    default = {
        "detected": False,
        "overlap": 0,
        "median_log_shift": 0.0,
        "median_shift_pct": 0.0,
        "mad": 0.0,
        "robust_standard_error": 0.0,
        "consistent_fraction": 0.0,
        "threshold_log": max(0.0, float(min_shift_bps)) / 10_000.0,
    }
    if cached is None or fresh is None or cached.empty or fresh.empty:
        return default
    try:
        old = pd.to_numeric(cached["Close"], errors="coerce").rename("old")
        new = pd.to_numeric(fresh["Close"], errors="coerce").rename("new")
        overlap = pd.concat([old, new], axis=1, join="inner").dropna()
        overlap = overlap[(overlap["old"] > 0) & (overlap["new"] > 0)]
        if len(overlap) < max(3, int(min_overlap)):
            return {**default, "overlap": len(overlap)}
        shifts = np.log(overlap["new"].to_numpy() / overlap["old"].to_numpy())
        median = float(np.median(shifts))
        mad = float(np.median(np.abs(shifts - median)))
        robust_sigma = 1.4826 * mad
        robust_se = robust_sigma / np.sqrt(len(shifts))
        economic_floor = max(0.0, float(min_shift_bps)) / 10_000.0
        threshold = max(economic_floor, 6.0 * robust_se)
        consistency_band = max(3.0 * robust_sigma, 0.0002)
        consistent_fraction = float(np.mean(np.abs(shifts - median) <= consistency_band))
        detected = abs(median) >= threshold and consistent_fraction >= 0.80
        return {
            "detected": bool(detected),
            "overlap": len(overlap),
            "median_log_shift": median,
            "median_shift_pct": (float(np.exp(median)) - 1.0) * 100.0,
            "mad": mad,
            "robust_standard_error": robust_se,
            "consistent_fraction": consistent_fraction,
            "threshold_log": threshold,
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("复权拼接诊断失败: %s", exc)
        return default


def _map_sina_columns(df: pd.DataFrame) -> pd.DataFrame:
    """新浪数据源列名映射（stock_zh_a_daily / stock_hk_daily）
    返回小写列名：date→index, open/high/low/close/volume 保留
    """
    # 新浪源列名已是英文小写：date, open, high, low, close, volume
    # 确保 date 列存在并设为索引
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date")
        df.index.name = "Date"
    # 标准化列名首字母大写
    col_map = {
        "open": "Open", "high": "High", "low": "Low",
        "close": "Close", "volume": "Volume",
    }
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
    for col in ["Open", "High", "Low", "Close", "Volume"]:
        if col not in df.columns:
            df[col] = np.nan
    return df


def _map_akshare_columns(df: pd.DataFrame) -> pd.DataFrame:
    """akshare DataFrame 列名映射为 Open/High/Low/Close/Volume 标准格式"""
    col_map = {
        "开盘": "Open",
        "最高": "High",
        "最低": "Low",
        "收盘": "Close",
        "成交量": "Volume",
    }
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
    # 日期列设为索引
    for date_col in ["日期", "date", "trade_date"]:
        if date_col in df.columns:
            df[date_col] = pd.to_datetime(df[date_col])
            df = df.set_index(date_col)
            df.index.name = "Date"
            break
    # 确保有必需的列
    for col in ["Open", "High", "Low", "Close", "Volume"]:
        if col not in df.columns:
            df[col] = np.nan
    return df


def _is_a_share(symbol: str) -> bool:
    """判断是否是 A 股代码（6 位纯数字）"""
    return symbol.isdigit() and len(symbol) == 6


def _is_hk_stock(symbol: str) -> bool:
    """判断是否是港股代码（5 位数字，可能带前导零）"""
    return symbol.isdigit() and len(symbol) == 5


def _a_share_prefix(symbol: str) -> str:
    """判断 A 股代码的交易所前缀"""
    first = symbol[0]
    # 深市：0/3 开头（000xxx-004xxx 主板，300xxx 创业板，002xxx 中小板）
    # 沪市：6 开头（600xxx/601xxx/603xxx/605xxx 主板，688xxx 科创板）
    if first in ("0", "2", "3"):
        return f"sz{symbol}"
    if first == "6":
        return f"sh{symbol}"
    if first == "8":
        return f"sh{symbol}"  # 688 科创板
    if first == "4":
        return f"bj{symbol}"  # 北交所
    return f"sz{symbol}"  # fallback


def _eastmoney_secid(symbol: str) -> str:
    """Eastmoney secid for A-share/index daily K-line endpoints."""
    if _is_index(symbol):
        return _KNOWN_INDICES[symbol].replace("sh", "1.").replace("sz", "0.")
    first = symbol[0]
    market = "1" if first == "6" else "0"
    return f"{market}.{symbol}"


_EASTMONEY_CIRCUIT_LOCK = threading.Lock()
_EASTMONEY_CONSECUTIVE_FAILS = 0
_EASTMONEY_CIRCUIT_OPEN_UNTIL = 0.0
_EASTMONEY_CIRCUIT_THRESHOLD = 3
_EASTMONEY_CIRCUIT_COOLDOWN_SEC = 300.0


def _reset_eastmoney_circuit() -> None:
    """Reset Eastmoney K-line circuit breaker state (for tests)."""
    global _EASTMONEY_CONSECUTIVE_FAILS, _EASTMONEY_CIRCUIT_OPEN_UNTIL
    with _EASTMONEY_CIRCUIT_LOCK:
        _EASTMONEY_CONSECUTIVE_FAILS = 0
        _EASTMONEY_CIRCUIT_OPEN_UNTIL = 0.0


def _fetch_eastmoney_daily(symbol: str, period: str, *, adjust: str = "qfq") -> pd.DataFrame:
    """Fetch daily A-share/index bars from Eastmoney without py_mini_racer.

    AkShare's Sina path can instantiate py_mini_racer on some versions. The
    project-level py_mini_racer stub avoids a Windows V8 crash, but any AkShare
    code path that truly needs JS then returns empty data. Eastmoney's K-line
    API is plain JSON and keeps the selector from losing its whole candidate
    pool when that happens.
    """
    global _EASTMONEY_CONSECUTIVE_FAILS, _EASTMONEY_CIRCUIT_OPEN_UNTIL
    with _EASTMONEY_CIRCUIT_LOCK:
        if time.monotonic() < _EASTMONEY_CIRCUIT_OPEN_UNTIL:
            return pd.DataFrame()
    try:
        import requests

        fqt = {"none": "0", "qfq": "1", "hfq": "2"}.get(adjust, "1")
        base_url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": _eastmoney_secid(symbol),
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",
            "fqt": fqt,
            "beg": _parse_period_to_start(period),
            "end": "20500101",
            # Eastmoney applies lmt even when beg is supplied. Calendar days
            # safely over-request trading bars while keeping responses bounded.
            "lmt": str(max(200, min(_period_to_days(period), 5000))),
        }
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://quote.eastmoney.com/",
        }
        try:
            resp = requests.get(base_url, params=params, headers=headers, timeout=15)
        except Exception:
            resp = requests.get(
                base_url.replace("https://", "http://"),
                params=params,
                headers=headers,
                timeout=15,
            )
        resp.raise_for_status()
        payload = resp.json()
        klines = ((payload.get("data") or {}).get("klines") or [])
        if not klines:
            log.warning(f"eastmoney A股 {symbol} 返回空数据")
            return pd.DataFrame()
        rows = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) < 6:
                continue
            rows.append(
                {
                    "Date": pd.to_datetime(parts[0]),
                    "Open": float(parts[1]),
                    "Close": float(parts[2]),
                    "High": float(parts[3]),
                    "Low": float(parts[4]),
                    "Volume": float(parts[5]),
                }
            )
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).set_index("Date").sort_index()
        df.index.name = "Date"
        with _EASTMONEY_CIRCUIT_LOCK:
            _EASTMONEY_CONSECUTIVE_FAILS = 0
            _EASTMONEY_CIRCUIT_OPEN_UNTIL = 0.0
        return _apply_period_filter(df, period)
    except Exception as e:
        opened = False
        with _EASTMONEY_CIRCUIT_LOCK:
            _EASTMONEY_CONSECUTIVE_FAILS += 1
            fails = _EASTMONEY_CONSECUTIVE_FAILS
            if fails >= _EASTMONEY_CIRCUIT_THRESHOLD:
                _EASTMONEY_CIRCUIT_OPEN_UNTIL = time.monotonic() + _EASTMONEY_CIRCUIT_COOLDOWN_SEC
                opened = True
        if opened:
            log.warning(
                f"eastmoney A股 {symbol} 拉取失败: {e}（已连续失败 {fails} 次，熔断 {_EASTMONEY_CIRCUIT_COOLDOWN_SEC:.0f}s，后续直接走腾讯源）"
            )
        else:
            log.warning(f"eastmoney A股 {symbol} 拉取失败: {e}")
        return pd.DataFrame()


_TENCENT_CIRCUIT_LOCK = threading.Lock()
_TENCENT_CONSECUTIVE_FAILS = 0
_TENCENT_CIRCUIT_OPEN_UNTIL = 0.0
_TENCENT_CIRCUIT_THRESHOLD = 3
_TENCENT_CIRCUIT_COOLDOWN_SEC = 300.0


def _reset_tencent_circuit() -> None:
    """Reset Tencent K-line circuit breaker state (for tests)."""
    global _TENCENT_CONSECUTIVE_FAILS, _TENCENT_CIRCUIT_OPEN_UNTIL
    with _TENCENT_CIRCUIT_LOCK:
        _TENCENT_CONSECUTIVE_FAILS = 0
        _TENCENT_CIRCUIT_OPEN_UNTIL = 0.0


def _fetch_tencent_daily(symbol: str, period: str, adjust: str = "qfq") -> pd.DataFrame:
    """Direct Tencent K-line HTTP primary source — no akshare / py_mini_racer dependency.

    URL: https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get
    Response is plain JSON with kline entries: [date, open, close, high, low, volume]
    """
    global _TENCENT_CONSECUTIVE_FAILS, _TENCENT_CIRCUIT_OPEN_UNTIL
    with _TENCENT_CIRCUIT_LOCK:
        if time.monotonic() < _TENCENT_CIRCUIT_OPEN_UNTIL:
            return pd.DataFrame()
    try:
        import requests

        days = _period_to_days(period)
        if _is_index(symbol):
            # 腾讯指数也要求 qfq 参数位（虽然指数本身不除权），返回 day key
            prefix = _KNOWN_INDICES.get(symbol, _a_share_prefix(symbol))
            param = f"{prefix},day,,,{days},qfq"
            fq_mode = False
        else:
            prefix = _a_share_prefix(symbol)  # e.g. "sz002185"
            param = f"{prefix},day,,,{days},qfq"
            fq_mode = True
        url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
        resp = requests.get(
            url,
            params={"param": param},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            log.warning(f"tencent K线 {symbol} 返回错误: {payload.get('msg','')}")
            return pd.DataFrame()

        stock_data = (payload.get("data") or {}).get(prefix) or {}
        # qfqday key contains forward-adjusted daily bars; day key for index
        if fq_mode:
            klines = stock_data.get("qfqday") or stock_data.get("day") or []
        else:
            klines = stock_data.get("day") or []

        if not klines:
            log.warning(f"tencent K线 {symbol} 返回空K线数据")
            return pd.DataFrame()

        rows = []
        for row in klines:
            if len(row) < 6:
                continue
            rows.append({
                "Date": pd.to_datetime(row[0]),
                "Open": float(row[1]),
                "Close": float(row[2]),
                "High": float(row[3]),
                "Low": float(row[4]),
                "Volume": float(row[5]),
            })
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).set_index("Date").sort_index()
        df.index.name = "Date"
        with _TENCENT_CIRCUIT_LOCK:
            _TENCENT_CONSECUTIVE_FAILS = 0
            _TENCENT_CIRCUIT_OPEN_UNTIL = 0.0
        return _apply_period_filter(df, period)
    except Exception as e:
        opened = False
        with _TENCENT_CIRCUIT_LOCK:
            _TENCENT_CONSECUTIVE_FAILS += 1
            fails = _TENCENT_CONSECUTIVE_FAILS
            if fails >= _TENCENT_CIRCUIT_THRESHOLD:
                _TENCENT_CIRCUIT_OPEN_UNTIL = time.monotonic() + _TENCENT_CIRCUIT_COOLDOWN_SEC
                opened = True
        if opened:
            log.warning(
                f"tencent K线 {symbol} 拉取失败: {e}（已连续失败 {fails} 次，熔断 {_TENCENT_CIRCUIT_COOLDOWN_SEC:.0f}s，后续直接走东财源）"
            )
        else:
            log.warning(f"tencent K线 {symbol} 拉取失败: {e}")
        return pd.DataFrame()


def _fetch_a_share(symbol: str, period: str) -> pd.DataFrame:
    """拉 A 股日线：腾讯新接口 → 东财 → Sina（直连HTTP，不经过 akshare 以避免 py_mini_racer）"""
    # 1. 腾讯 K 线新接口（直连 HTTP，带前复权与熔断，无 py_mini_racer 依赖）
    df = _fetch_tencent_daily(symbol, period, adjust="qfq")
    if not df.empty:
        return df

    # 2. 东方财富 JSON API（带熔断备用）
    df = _fetch_eastmoney_daily(symbol, period, adjust="qfq")
    if not df.empty:
        return df

    # 3. 新浪日线（通过 akshare，可能触发 py_mini_racer — 最后兜底）
    try:
        import akshare as ak
        sina_symbol = _a_share_prefix(symbol)
        df = ak.stock_zh_a_daily(symbol=sina_symbol, adjust="qfq")
        if df is None or df.empty:
            log.warning(f"akshare A股 {sina_symbol} 返回空数据")
            return pd.DataFrame()
        df = _map_sina_columns(df)
        return _apply_period_filter(df, period)
    except Exception as e:
        log.error(f"akshare A股 {symbol} 拉取失败: {e}")
        return pd.DataFrame()


def _fetch_hk_stock(symbol: str, period: str) -> pd.DataFrame:
    """拉港股日线（腾讯直连优先，AkShare 仅作降级）。"""
    try:
        from utils.cn_market_provider import fetch_history as _cn_fetch_history

        df = _cn_fetch_history(f"{str(symbol).zfill(5)}.HK", period)
        if df is not None and not df.empty:
            return df
        log.warning(f"cn_market_provider 港股 {symbol} 返回空数据")
    except Exception as e:
        log.warning(f"cn_market_provider 港股 {symbol} 拉取失败: {e}")

    try:
        import akshare as ak

        df = ak.stock_hk_daily(symbol=symbol, adjust="qfq")
        if df is not None and not df.empty:
            df = _map_sina_columns(df)
            return _apply_period_filter(df, period)
        log.warning(f"akshare 港股 {symbol} 返回空数据")
    except Exception as e:
        log.error(f"akshare 港股 {symbol} 拉取失败: {e}")

    return pd.DataFrame()



# 已知指数代码 → 前缀映射（避免与 A 股代码冲突，如 000001 既是平安银行也是上证指数）
_KNOWN_INDICES = {
    "000001": "sh000001",   # 上证指数
    "399001": "sz399001",   # 深证成指
    "399006": "sz399006",   # 创业板指
    "000016": "sh000016",   # 上证50
    "000300": "sh000300",   # 沪深300
    "000688": "sh000688",   # 科创50
    "000905": "sh000905",   # 中证500
}


def _is_index(symbol: str) -> bool:
    """判断是否是指数代码"""
    return symbol in _KNOWN_INDICES


def _fetch_index(symbol: str, period: str) -> pd.DataFrame:
    """拉指数数据：腾讯直连优先（快），eastmoney 兜底，akshare 最后"""
    df = _fetch_tencent_daily(symbol, period, adjust="none")
    if not df.empty:
        return df
    df = _fetch_eastmoney_daily(symbol, period, adjust="none")
    if not df.empty:
        return df
    try:
        sina_symbol = _KNOWN_INDICES.get(symbol, f"sh{symbol}")
        import akshare as ak
        df = ak.stock_zh_a_daily(symbol=sina_symbol)  # 指数不需要 adjust 参数
        if df is None or df.empty:
            log.warning(f"akshare 指数 {sina_symbol} 返回空数据")
            return pd.DataFrame()
        df = _map_sina_columns(df)
        return _apply_period_filter(df, period)
    except Exception as e:
        log.error(f"akshare 指数 {symbol} 拉取失败: {e}")
        return pd.DataFrame()


# ==========================================
# 对外接口（与 exchange_fee.py 兼容）
# ==========================================


def get_history_data(
    symbol: str,
    period: str = "2y",
    as_of_date: Optional[str] = None,
    *,
    required_through: Optional[str] = None,
) -> pd.DataFrame:
    """拉历史数据；可选 required_through 要求缓存覆盖该完整交易日。

    as_of_date 是排他的历史截点，未指定 required_through 时保留原缓存策略。
    """
    if RUNNING_ON_PHONE:
        import requests
        try:
            server_ip = os.getenv("INVEST_SERVER_IP")
            if not server_ip:
                raise ValueError("INVEST_SERVER_IP environment variable is not set")
            server_port = os.getenv("INVEST_SERVER_PORT", "8765")
            url = f"http://{server_ip}:{server_port}/api/stock/history?symbol={symbol}&period={period}"
            resp = requests.get(url, timeout=15)
            if resp.status_code == 200:
                res = resp.json()
                if res.get("success") and res.get("data"):
                    df = pd.DataFrame(res["data"])
                    if not df.empty:
                        df["Date"] = pd.to_datetime(df["Date"])
                        df = df.set_index("Date")
                        return df
            log.warning(f"Phone fetch history failed: {resp.text if resp else 'No response'}")
        except Exception as e:
            log.error(f"Phone fetch history error: {e}")
        return pd.DataFrame()

    symbol = symbol.strip().upper()

    # 0. SQLite cache first. This prevents each monitor round from re-fetching
    # the same 2y daily bars from akshare for every symbol.
    cache_days = _period_to_days(period) + 10
    cached = _STORE.get_history_df(symbol, days=cache_days)
    cached = _apply_cutoff(_apply_period_filter(cached, period), as_of_date)
    complete = (not required_through or (not cached.empty
                and str(cached.index.max())[:10] >= required_through))
    if as_of_date and not cached.empty and complete:
        return cached
    if _cache_is_fresh(cached) and complete:
        return cached

    # 路由优先级：指数 > A股 > 港股（指数代码可能与 A 股代码冲突，如 000001）
    is_a_share_route = False
    if _is_index(symbol):
        df = _fetch_index(symbol, period)
    elif _is_a_share(symbol):
        is_a_share_route = True
        df = _fetch_a_share(symbol, period)
    elif _is_hk_stock(symbol):
        df = _fetch_hk_stock(symbol, period)
    else:
        log.warning(f"akshare 无法识别 symbol: {symbol}，尝试作为 A 股代码")
        is_a_share_route = True
        df = _fetch_a_share(symbol, period)

    if not df.empty:
        splice = adjustment_splice_diagnostics(cached, df) if is_a_share_route else {"detected": False}
        if splice.get("detected"):
            log.warning(
                "检测到 %s 前复权基准平移 %.4f%%（overlap=%s, MAD=%.8f），执行两年全量替换",
                symbol,
                float(splice.get("median_shift_pct", 0.0)),
                splice.get("overlap", 0),
                float(splice.get("mad", 0.0)),
            )
            full = df if period == "2y" else _fetch_a_share(symbol, "2y")
            if not full.empty:
                _save_to_cache(
                    symbol,
                    full,
                    source="akshare:qfq:adjustment_basis_refresh",
                    replace=True,
                )
                df = _apply_period_filter(full, period)
            else:
                log.error("%s 复权基准变化后两年全量刷新失败，保留旧缓存且不拼接新数据", symbol)
        else:
            _save_to_cache(symbol, df, source="akshare")

    # as_of_date 过滤（回测穿越防护）
    return _apply_cutoff(df, as_of_date)


_MACRO_CACHE: dict = {}


def _empty_macro(as_of: str) -> dict:
    return {"as_of": as_of, "cn_10y_bond": None, "usdcny": None, "north_flow": None,
            "sh_index": None, "sh_index_change_pct": None}


def _empty_historical_macro(day: str) -> dict:
    return {**_empty_macro(day), "mode": "historical", "observed_at": None, "sh_index_date": None}


def _historical_macro(day: str) -> dict:
    out = _empty_historical_macro(day)
    try:
        observation, closes = _STORE.get_macro_before(day)
    except sqlite3.Error as e:
        log.warning("无法读取历史宏观记录 %s: %s", day, e)
        return out
    if observation:
        out["observed_at"], out["cn_10y_bond"], out["usdcny"], out["north_flow"] = observation
    if closes:
        session, close = closes[0]
        if close is not None and np.isfinite(close) and close > 0:
            out.update(sh_index_date=session, sh_index=round(close, 2))
            prev = closes[1][1] if len(closes) > 1 else None
            if prev is not None and np.isfinite(prev) and prev > 0:
                out["sh_index_change_pct"] = round((close / prev - 1) * 100, 2)
    return out


def get_macro_snapshot(as_of_date: Optional[str] = None) -> dict:
    """Without a date return live data; YYYY-MM-DD means before that day in Shanghai."""
    historical = as_of_date is not None
    if historical and date.fromisoformat(as_of_date).isoformat() != as_of_date:
        raise ValueError("as_of_date must be YYYY-MM-DD")
    if RUNNING_ON_PHONE:
        import requests
        try:
            server_ip = os.getenv("INVEST_SERVER_IP")
            if not server_ip:
                raise ValueError("INVEST_SERVER_IP environment variable is not set")
            server_port = os.getenv("INVEST_SERVER_PORT", "8765")
            url = f"http://{server_ip}:{server_port}/api/stock/macro"
            resp = requests.get(url, params={"as_of_date": as_of_date} if historical else None, timeout=15)
            if resp.status_code == 200:
                res = resp.json()
                if res.get("success") and isinstance(res.get("macro_data"), dict):
                    snap = res["macro_data"]
                    if not historical or (snap.get("mode") == "historical" and snap.get("as_of") == as_of_date):
                        return snap
            log.warning("Phone macro snapshot unavailable or not for the requested date")
        except Exception as e:
            log.error(f"Phone fetch macro snapshot error: {e}")
        if historical:
            return _empty_historical_macro(as_of_date)
        return _empty_macro(datetime.now().isoformat(timespec="seconds"))

    if historical:
        return _historical_macro(as_of_date)

    # 5 分钟缓存：同一轮监控里 17 只股票不用每只都拉一遍国债+北向（耗时 16s×17）
    global _MACRO_CACHE
    now = datetime.now()
    if _MACRO_CACHE and (now - _MACRO_CACHE["_ts"]).total_seconds() < 300:
        return {k: v for k, v in _MACRO_CACHE.items() if k != "_ts"}
    out = _empty_macro(now.isoformat(timespec="seconds"))

    # 1. 中国10年期国债收益率
    try:
        import akshare as ak
        bond_df = ak.bond_china_yield()
        if bond_df is not None and not bond_df.empty:
            col_10y = None
            for c in bond_df.columns:
                if "10" in str(c):
                    col_10y = c
                    break
            if col_10y is None and len(bond_df.columns) > 1:
                col_10y = bond_df.columns[-2]  # 通常倒数第二列是 10 年期
            if col_10y:
                out["cn_10y_bond"] = round(float(bond_df[col_10y].iloc[-1]), 4)
            else:
                out["cn_10y_bond"] = None
        else:
            out["cn_10y_bond"] = None
    except Exception as e:
        log.warning(f"akshare 国债收益率拉取失败: {e}")
        out["cn_10y_bond"] = None

    # 2. 在岸人民币汇率
    try:
        import akshare as ak
        fx_df = ak.fx_spot_quote()
        if fx_df is not None and not fx_df.empty:
            # fx_spot_quote 返回多币种对人民币报价
            usd_row = fx_df[fx_df.iloc[:, 0].astype(str).str.contains("美元|USD", case=False, na=False)]
            if not usd_row.empty:
                out["usdcny"] = round(float(usd_row.iloc[0, -1]), 4)
            else:
                out["usdcny"] = None
        else:
            out["usdcny"] = None
    except Exception as e:
        log.warning(f"akshare 外汇汇率拉取失败: {e}")
        out["usdcny"] = None

    # 3. 上证指数
    try:
        from utils.market_data_provider import get_history_data as _prov_get_history_data
        sh_df = _prov_get_history_data("000001", "5d", as_of_date=as_of_date)
        if not sh_df.empty and len(sh_df) >= 2:
            out["sh_index"] = round(float(sh_df["Close"].iloc[-1]), 2)
            prev = float(sh_df["Close"].iloc[-2])
            cur = float(sh_df["Close"].iloc[-1])
            out["sh_index_change_pct"] = round((cur / prev - 1) * 100, 2)
        else:
            out["sh_index"] = None
            out["sh_index_change_pct"] = None
    except Exception as e:
        log.warning(f"akshare 上证指数拉取失败: {e}")
        out["sh_index"] = None
        out["sh_index_change_pct"] = None

    # 4. 北向资金净流入（沪股通(第0行)+深股通(第1行)净买额合计）
    try:
        import akshare as ak
        summary = ak.stock_hsgt_fund_flow_summary_em()
        if summary is not None and not summary.empty and len(summary) >= 2:
            col_net = 5  # 成交净买额 (net daily buy, 100M CNY)
            try:
                sh = float(summary.iloc[0, col_net])  # 沪股通
                sz = float(summary.iloc[1, col_net])  # 深股通
                if sh == sh and sz == sz:  # not NaN
                    out["north_flow"] = round(sh + sz, 2)
                elif sh == sh:
                    out["north_flow"] = round(sh, 2)
                elif sz == sz:
                    out["north_flow"] = round(sz, 2)
            except (ValueError, TypeError, IndexError):
                pass
    except Exception:
        # 北向资金接口可能不稳定，静默降级
        out["north_flow"] = None

    import math
    def _sanitize(d: dict) -> dict:
        res = {}
        for k, v in d.items():
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                res[k] = None
            else:
                res[k] = v
        return res

    out = _sanitize(out)
    # Timestamp after all fetches, so a request spanning midnight cannot be backdated.
    observed_at = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="microseconds")
    try:
        _STORE.record_macro_observation(observed_at, out)
    except Exception as e:
        log.warning("未能归档宏观观测；实时结果仍可用: %s", e)
    _MACRO_CACHE = {**out, "_ts": now}
    return out


def get_macro_data() -> str:
    """返回格式化的国内宏观指标文本（替代原有 VIX/TNX 报告）

    Returns:
        中文格式的宏观快照字符串
    """
    snap = get_macro_snapshot()

    lines = ["--- 国内宏观指标 ---"]
    if snap.get("cn_10y_bond") is not None:
        lines.append(f"1. 中国10年期国债收益率: {snap['cn_10y_bond']:.2f}%")
        lines.append("   *注意: 国债收益率上行→资金成本上升，压制股市估值；下行→利好成长股*")

    if snap.get("usdcny") is not None:
        lines.append(f"2. 在岸人民币 (USDCNY): {snap['usdcny']:.4f}")
        lines.append("   *注意: 人民币贬值→外资流出压力；升值→利好A股*")

    if snap.get("sh_index") is not None:
        change_str = f"({snap['sh_index_change_pct']:+.2f}%)" if snap.get("sh_index_change_pct") else ""
        lines.append(f"3. 上证指数: {snap['sh_index']:.0f} {change_str}")

    if snap.get("north_flow") is not None:
        direction = "净流入" if snap["north_flow"] > 0 else "净流出"
        lines.append(f"4. 北向资金: {direction} {abs(snap['north_flow']):.1f}亿元")
        lines.append("   *注意: 北向持续净流入→外资看多A股*")

    return "\n".join(lines)


def analyze_multi_timeframe(hist: pd.DataFrame, title: str) -> str:
    """多周期技术分析（直接复用 exchange_fee 的逻辑）

    本函数作为桥接：akshare_data.get_history_data() → exchange_fee.analyze_multi_timeframe()
    """
    from utils.exchange_fee import analyze_multi_timeframe as _orig
    return _orig(hist, title)


__all__ = [
    "get_history_data",
    "get_macro_snapshot",
    "get_macro_data",
    "analyze_multi_timeframe",
]
