from datetime import datetime, timedelta
import sys
import types

import pandas as pd
import pytest

from utils.akshare_data import (
    _apply_period_filter,
    _cache_is_fresh,
    adjustment_splice_diagnostics,
)


def test_akshare_cache_freshness_uses_latest_cached_date():
    fresh = pd.DataFrame(
        {"Close": [1.0] * 150},
        index=pd.to_datetime([(datetime.now() - timedelta(days=i)).date() for i in range(150)][::-1]),
    )
    stale = pd.DataFrame(
        {"Close": [1.0] * 150},
        index=pd.to_datetime([(datetime.now() - timedelta(days=30 + i)).date() for i in range(150)][::-1]),
    )

    assert _cache_is_fresh(fresh)
    assert not _cache_is_fresh(stale)


def test_akshare_period_filter_keeps_requested_window():
    old = datetime.now() - timedelta(days=120)
    recent = datetime.now() - timedelta(days=10)
    df = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.to_datetime([old, recent]))

    filtered = _apply_period_filter(df, "1mo")

    assert list(filtered["Close"]) == [2.0]


def test_adjustment_splice_detects_uniform_log_price_shift():
    dates = pd.date_range("2026-01-01", periods=40, freq="B")
    cached = pd.DataFrame({"Close": [100 + i for i in range(40)]}, index=dates)
    fresh = pd.DataFrame({"Close": cached["Close"] * 1.025}, index=dates)

    diagnostics = adjustment_splice_diagnostics(cached, fresh)

    assert diagnostics["detected"] is True
    assert diagnostics["overlap"] == 40
    assert diagnostics["median_shift_pct"] == pytest.approx(2.5, abs=1e-8)
    assert diagnostics["consistent_fraction"] == 1.0


def test_adjustment_splice_rejects_nonuniform_provider_noise():
    dates = pd.date_range("2026-01-01", periods=40, freq="B")
    cached = pd.DataFrame({"Close": [100.0] * 40}, index=dates)
    ratios = [1.02 if i % 2 else 0.98 for i in range(40)]
    fresh = pd.DataFrame({"Close": [100.0 * ratio for ratio in ratios]}, index=dates)

    diagnostics = adjustment_splice_diagnostics(cached, fresh)

    assert diagnostics["detected"] is False


def test_history_refresh_replaces_whole_symbol_when_basis_changes(monkeypatch):
    import utils.akshare_data as ak

    dates = pd.date_range(datetime.now() - timedelta(days=220), periods=160, freq="B")
    cached = pd.DataFrame({"Close": [100.0] * 160}, index=dates)
    fresh = pd.DataFrame(
        {
            "Open": [102.0] * 160,
            "High": [103.0] * 160,
            "Low": [101.0] * 160,
            "Close": [102.0] * 160,
            "Volume": [1000.0] * 160,
        },
        index=dates,
    )
    full = pd.concat([fresh.iloc[:20], fresh]).sort_index().loc[lambda frame: ~frame.index.duplicated(keep="last")]

    class FakeStore:
        def __init__(self):
            self.replacements = []

        def get_history_df(self, symbol, days=730):
            return cached.copy()

        def save_generic_price(self, *args, **kwargs):
            raise AssertionError("basis shift must not merge row-by-row")

        def replace_generic_history(self, symbol, rows, source):
            self.replacements.append((symbol, list(rows), source))

    store = FakeStore()
    monkeypatch.setattr(ak, "_STORE", store)
    monkeypatch.setattr(ak, "_cache_is_fresh", lambda df: False)
    monkeypatch.setattr(ak, "_is_index", lambda symbol: False)
    monkeypatch.setattr(ak, "_is_a_share", lambda symbol: True)
    monkeypatch.setattr(ak, "_fetch_a_share", lambda symbol, period: full.copy() if period == "2y" else fresh.copy())

    result = ak.get_history_data("600000", "1y")

    assert not result.empty
    assert len(store.replacements) == 1
    assert store.replacements[0][0] == "600000"
    assert "adjustment_basis_refresh" in store.replacements[0][2]


def test_hk_history_prefers_tencent_route_before_akshare(monkeypatch):
    import utils.akshare_data as ak

    expected = pd.DataFrame(
        {"Close": [10.0, 10.5]},
        index=pd.date_range("2026-01-01", periods=2),
    )
    fake_cn = types.ModuleType("utils.cn_market_provider")
    fake_cn.fetch_history = lambda symbol, period: expected.copy()
    fake_akshare = types.ModuleType("akshare")

    def fail_akshare(**kwargs):
        raise AssertionError("AkShare fallback must not run when Tencent data is available")

    fake_akshare.stock_hk_daily = fail_akshare
    monkeypatch.setitem(sys.modules, "utils.cn_market_provider", fake_cn)
    monkeypatch.setitem(sys.modules, "akshare", fake_akshare)

    result = ak._fetch_hk_stock("00700", "2y")

    pd.testing.assert_frame_equal(result, expected)


def test_required_through_refreshes_even_historical_cache_hit(monkeypatch):
    from types import SimpleNamespace
    import utils.akshare_data as ak

    cached = pd.DataFrame({"Close": [10.0]*180}, index=pd.bdate_range(end="2026-10-29", periods=180))
    fresh = pd.concat([cached, pd.DataFrame({"Close": [10.1]}, index=pd.to_datetime(["2026-10-30"]))])
    fetched = []
    monkeypatch.setattr(ak, "_STORE", SimpleNamespace(get_history_df=lambda *a, **kw: cached.copy()))
    monkeypatch.setattr(ak, "_cache_is_fresh", lambda df: True)
    monkeypatch.setattr(ak, "_save_to_cache", lambda *a, **kw: None)
    def fetch(*args):
        fetched.append(args)
        return fresh.copy()
    monkeypatch.setattr(ak, "_fetch_a_share", fetch)
    old = ak.get_history_data("600001", "2y", as_of_date="2026-10-31")
    assert str(old.index[-1].date()) == "2026-10-29" and not fetched
    new = ak.get_history_data("600001", "2y", as_of_date="2026-10-31", required_through="2026-10-30")
    assert str(new.index[-1].date()) == "2026-10-30" and len(fetched) == 1



def test_eastmoney_daily_circuit_breaker_skips_requests_after_three_failures(monkeypatch):
    import utils.akshare_data as ak

    ak._reset_eastmoney_circuit()
    get_calls = []

    def _fail_get(*args, **kwargs):
        get_calls.append(args[0])
        raise RuntimeError("502 Server Error")

    monkeypatch.setattr("requests.get", _fail_get)

    for sym in ("600001", "600002", "600003"):
        df = ak._fetch_eastmoney_daily(sym, "1y")
        assert df.empty
    # Each failure tries https + http = 2 requests; 3 failures = 6 calls total.
    assert len(get_calls) == 6

    # 4th call while circuit is open skips requests.get.
    assert ak._fetch_eastmoney_daily("600004", "1y").empty
    assert len(get_calls) == 6

    # Resetting circuit restores requests and a successful response clears consecutive failure count.
    ak._reset_eastmoney_circuit()

    class _OkResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"klines": ["2026-12-28,10.0,10.5,10.6,9.9,1000"]}}

    ok_calls = []
    monkeypatch.setattr("requests.get", lambda *a, **kw: ok_calls.append(a[0]) or _OkResp())
    ok_df = ak._fetch_eastmoney_daily("600005", "1y")
    assert not ok_df.empty
    assert len(ok_calls) == 1
    assert ak._EASTMONEY_CONSECUTIVE_FAILS == 0
    ak._reset_eastmoney_circuit()


def test_a_share_prefers_tencent_newfqkline_and_circuit_breaks_to_eastmoney(monkeypatch):
    import utils.akshare_data as ak

    ak._reset_tencent_circuit()
    ak._reset_eastmoney_circuit()

    em_df = pd.DataFrame(
        {"Open": [10.0], "High": [10.5], "Low": [9.8], "Close": [10.2], "Volume": [1000.0]},
        index=pd.to_datetime(["2026-12-28"]),
    )
    em_calls = []
    monkeypatch.setattr(
        ak,
        "_fetch_eastmoney_daily",
        lambda sym, period, adjust="qfq": em_calls.append(sym) or em_df.copy(),
    )

    class _TxOkResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "code": 0,
                "data": {
                    "sh600036": {
                        "qfqday": [["2026-12-28", "43.0", "44.1", "44.5", "42.9", "100000"]],
                    }
                },
            }

    tx_urls = []
    monkeypatch.setattr("requests.get", lambda url, *a, **kw: tx_urls.append(url) or _TxOkResp())
    primary = ak._fetch_a_share("600036", "1y")
    assert not primary.empty
    assert tx_urls == ["https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"]
    assert em_calls == []

    # 3 consecutive Tencent failures open circuit and 4th _fetch_a_share skips requests.get.
    fail_urls = []

    def _fail_get(url, *a, **kw):
        fail_urls.append(url)
        raise RuntimeError("501 Not Implemented")

    monkeypatch.setattr("requests.get", _fail_get)
    for sym in ("600001", "600002", "600003"):
        assert ak._fetch_tencent_daily(sym, "1y").empty
    assert len(fail_urls) == 3

    fallback = ak._fetch_a_share("600004", "1y")
    assert len(fail_urls) == 3
    assert em_calls == ["600004"]
    assert not fallback.empty
    ak._reset_tencent_circuit()
    ak._reset_eastmoney_circuit()
