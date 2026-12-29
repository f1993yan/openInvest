"""utils/browser_scraper.py — 用 Playwright Chromium 模拟浏览器抓取东方财富数据

akshare 的 requests 直连东方财富经常被反爬封 IP，这里用真实浏览器绕过。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

_BROWSER = None
_CONTEXT = None


def _get_page(url: str, *, timeout: int = 30000):
    """打开一个页面，返回 page 对象。复用同一个浏览器实例。"""
    global _BROWSER, _CONTEXT
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.warning("playwright 未安装，浏览器爬虫不可用")
        return None

    if _BROWSER is None:
        pw = sync_playwright().start()
        _BROWSER = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        _CONTEXT = _BROWSER.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1920, "height": 1080},
            locale="zh-CN",
        )
        _CONTEXT.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome={runtime:{}};"
        )

    page = _CONTEXT.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        return page
    except Exception as e:
        log.warning("playwright goto %s failed: %s", url, e)
        page.close()
        return None


def _is_a_share_code(symbol: str) -> bool:
    return symbol.isdigit() and len(symbol) == 6 and symbol[0] in {"0", "2", "3", "4", "6", "8"}


def fetch_northbound_stocks_browser(max_stocks: int = 20) -> List[Dict[str, Any]]:
    """获取沪深股通十大成交活跃股（优先 datacenter RPT_MUTUAL_TOP10DEAL，失败降级浏览器）。"""
    try:
        import requests
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params = {
            "sortColumns": "TRADE_DATE,RANK",
            "sortTypes": "-1,1",
            "pageSize": max(20, max_stocks),
            "pageNumber": 1,
            "reportName": "RPT_MUTUAL_TOP10DEAL",
            "columns": "TRADE_DATE,SECURITY_CODE,SECURITY_NAME,MUTUAL_TYPE,NET_BUY_AMT,DEAL_AMT,CHANGE_RATE,CLOSE_PRICE,RANK",
            "filter": '(MUTUAL_TYPE in ("001","003"))',
            "source": "WEB",
            "client": "WEB",
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://data.eastmoney.com/hsgtcg/list.html",
        }
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        body = resp.json()
        data = (body.get("result") or {}).get("data") or []
        if data:
            latest_date = max(str(item.get("TRADE_DATE") or "") for item in data)
            latest_rows = [item for item in data if str(item.get("TRADE_DATE") or "") == latest_date]
            latest_rows.sort(key=lambda item: float(item.get("DEAL_AMT") or 0), reverse=True)
            results: List[Dict[str, Any]] = []
            seen: set[str] = set()
            for item in latest_rows:
                symbol = str(item.get("SECURITY_CODE") or "").strip()
                if not _is_a_share_code(symbol) or symbol in seen:
                    continue
                seen.add(symbol)
                name = str(item.get("SECURITY_NAME") or symbol).strip()
                raw_net_buy = item.get("NET_BUY_AMT")
                deal_amt = float(item.get("DEAL_AMT") or 0)
                net_buy = float(raw_net_buy) if raw_net_buy is not None else deal_amt
                change_pct = float(item.get("CHANGE_RATE") or 0)
                mutual_type = str(item.get("MUTUAL_TYPE") or "").strip()
                channel = "沪股通" if mutual_type == "001" else "深股通"
                if raw_net_buy is not None:
                    reason = f"{channel}净买 {net_buy/10000:,.0f}万"
                else:
                    reason = f"{channel}十大成交活跃股，成交额 {deal_amt/1e8:.2f}亿"
                results.append({
                    "symbol": symbol,
                    "name": name,
                    "market": "A股",
                    "net_buy_cny": net_buy,
                    "deal_amt_cny": deal_amt,
                    "change_pct": change_pct,
                    "source": "eastmoney_top10deal",
                    "reason": reason,
                })
                if len(results) >= max_stocks:
                    break
            if results:
                log.info("东方财富沪深股通十大成交活跃股: %d 只", len(results))
                return results
    except Exception as e:
        log.warning("东方财富沪深股通十大成交活跃股API失败: %s", e)

    # 降级到浏览器拦截
    page = _get_page("https://data.eastmoney.com/hsgtcg/list.html", timeout=30000)
    if page is None:
        return []

    api_data: List[Dict] = []

    def _on_response(resp):
        url = resp.url
        if "push2" in url and "clist" in url:
            try:
                body = resp.json()
                diff = body.get("data", {}).get("diff", [])
                if isinstance(diff, list):
                    api_data.extend(diff)
                elif isinstance(diff, dict):
                    api_data.extend(list(diff.values()))
            except Exception:
                pass

    page.on("response", _on_response)
    results: List[Dict[str, Any]] = []
    try:
        page.reload(wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(8000)

        for item in api_data[:max_stocks]:
            symbol = str(item.get("f12", "")).strip()
            name = str(item.get("f14", "")).strip()
            net_buy = float(item.get("f62", 0) or 0)
            change_pct = float(item.get("f3", 0) or 0)
            if symbol and len(symbol) == 6:
                results.append({
                    "symbol": symbol, "name": name, "market": "A股",
                    "net_buy_cny": net_buy, "change_pct": change_pct,
                    "source": "eastmoney_browser",
                    "reason": f"北向净买 {net_buy/10000:,.0f}万" if abs(net_buy) > 10000 else "北向持仓",
                })

        log.info("浏览器抓取北向个股: %d 只", len(results))
    except Exception as e:
        log.warning("浏览器抓取北向个股失败: %s", e)
    finally:
        page.close()

    return results


def _fetch_eastmoney_sector_leaders(bk_code: str, sector: str, *, max_leaders: int = 5) -> List[Dict[str, Any]]:
    """通过东方财富 bkzj API 获取单个板块的主力净流入前排成分股。"""
    if not bk_code or max_leaders <= 0:
        return []
    try:
        import requests
    except ImportError:
        return []

    url = "https://data.eastmoney.com/dataapi/bkzj/getbkzj"
    params = {
        "key": "f62",
        "code": f"b:{bk_code}",
        "p": 1,
        "pz": max_leaders,
        "po": 1,
        "np": 1,
        "ut": "b2884a19c7fd4e889ee4437c423b4575",
        "fltt": 2,
        "invt": 2,
        "fields": "f12,f14,f2,f3,f62",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://data.eastmoney.com/bkzj/hy.html",
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        diff = resp.json().get("data", {}).get("diff", [])
    except Exception as e:
        log.warning("东方财富板块成分股API失败 (%s/%s): %s", sector, bk_code, e)
        return []

    leaders: List[Dict[str, Any]] = []
    for index, item in enumerate(diff, start=1):
        symbol = str(item.get("f12", "")).strip()
        if not _is_a_share_code(symbol):
            continue
        name = str(item.get("f14", "") or symbol).strip()
        net_inflow = float(item.get("f62", 0) or 0)
        change_pct = float(item.get("f3", 0) or 0)
        leaders.append({
            "symbol": symbol,
            "name": name,
            "reason": f"{sector}板块内资金流排名第 {index}",
            "main_net_inflow_cny": net_inflow,
            "change_pct": change_pct,
        })
        if len(leaders) >= max_leaders:
            break
    return leaders


def fetch_sector_flow_browser(max_sectors: int = 10, max_leaders: int = 5) -> List[Dict[str, Any]]:
    """直接调用东方财富板块资金流 API（带正确 headers，不经过浏览器），并并发补齐板块成分股。"""
    try:
        import requests
    except ImportError:
        return []

    url = "https://data.eastmoney.com/dataapi/bkzj/getbkzj"
    params = {
        "key": "f62", "code": "m:90+s:4",
        "p": 1, "pz": max_sectors, "po": 1, "np": 1,
        "ut": "b2884a19c7fd4e889ee4437c423b4575",
        "fltt": 2, "invt": 2,
        "fields": "f12,f14,f2,f3,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://data.eastmoney.com/bkzj/hy.html",
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        resp.raise_for_status()
        diff = resp.json().get("data", {}).get("diff", [])
    except Exception as e:
        log.warning("东方财富板块资金流API失败: %s", e)
        return []

    results: List[Dict[str, Any]] = []
    sectors_to_fetch: List[tuple[int, str, str]] = []
    for index, item in enumerate(diff[:max_sectors], start=1):
        sector = str(item.get("f14", "")).strip()
        if not sector:
            continue
        bk_code = str(item.get("f12", "")).strip()
        change_pct = float(item.get("f3", 0) or 0)
        net_inflow = float(item.get("f62", 0) or 0)
        idx = len(results)
        results.append({
            "rank": index,
            "sector": sector,
            "change_pct": change_pct,
            "main_net_inflow_cny": net_inflow,
            "fund_flow_source": "eastmoney_api",
            "leaders": [],
        })
        if bk_code and max_leaders > 0:
            sectors_to_fetch.append((idx, bk_code, sector))

    if sectors_to_fetch:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=min(len(sectors_to_fetch), 8)) as pool:
            futures = {
                pool.submit(_fetch_eastmoney_sector_leaders, bk_code, sector, max_leaders=max_leaders): idx
                for idx, bk_code, sector in sectors_to_fetch
            }
            for future in as_completed(futures, timeout=30):
                idx = futures[future]
                try:
                    results[idx]["leaders"] = future.result(timeout=12)
                except Exception:
                    results[idx]["leaders"] = []

    log.info("东方财富板块资金流: %d 个板块", len(results))
    return results


def fetch_baidu_hot_browser(max_items: int = 20) -> List[Dict[str, str]]:
    """用浏览器抓取百度热搜（备用方案，baidu_hot API 超时时用）。"""
    url = "https://top.baidu.com/board?tab=realtime"
    page = _get_page(url, timeout=20000)
    if page is None:
        return []

    results: List[Dict[str, str]] = []
    try:
        page.wait_for_selector("[class*=title_]", timeout=8000)
        items = page.query_selector_all("[class*=title_]")
        for item in items[:max_items]:
            title = item.inner_text().strip()
            if title and len(title) > 2:
                results.append({"title": title})
        log.info("浏览器抓取百度热搜: %d 条", len(results))
    except Exception as e:
        log.warning("浏览器抓取百度热搜失败: %s", e)
    finally:
        page.close()

    return results


def close_browser():
    """关闭浏览器实例（进程退出时调用）。"""
    global _BROWSER, _CONTEXT
    try:
        if _CONTEXT:
            _CONTEXT.close()
        if _BROWSER:
            _BROWSER.close()
    except Exception:
        pass
    _BROWSER = None
    _CONTEXT = None
