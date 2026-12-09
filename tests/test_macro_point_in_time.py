import importlib
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest


DAY = "2024-05-01"
FIELDS = ("cn_10y_bond", "usdcny", "north_flow", "sh_index", "sh_index_change_pct")


@pytest.fixture
def macro(tmp_path, monkeypatch):
    import db.market_store as ms

    monkeypatch.setattr(ms, "DB_PATH", str(tmp_path / "quotes.db"))
    from utils import akshare_data as data

    store = ms.MarketStore()
    monkeypatch.setattr(data, "_STORE", store)
    monkeypatch.setattr(data, "_MACRO_CACHE", {})
    monkeypatch.setattr(data, "RUNNING_ON_PHONE", False)
    yield data, store
    store.close()


def test_future_observations_and_closes_do_not_change_history(macro):
    data, store = macro
    prior = "2024-04-30T23:59:59.999999+08:00"
    store.record_macro_observation(prior, {"cn_10y_bond": 2.1, "usdcny": 7.1, "north_flow": 0.0})
    for day, price in (("2024-04-29", 100), ("2024-04-30", 102)):
        store.save_generic_price("000001", day, price, source="akshare")
    then = data.get_macro_snapshot(DAY)
    assert then == {"as_of": DAY, "mode": "historical", "observed_at": prior, "sh_index_date": "2024-04-30",
                    "cn_10y_bond": 2.1, "usdcny": 7.1, "north_flow": 0, "sh_index": 102,
                    "sh_index_change_pct": 2}
    for day in (DAY, "2024-05-20"):
        store.record_macro_observation(day + "T00:00:00.000000+08:00",
                                      {"cn_10y_bond": 99, "usdcny": 88, "north_flow": 999})
        store.save_generic_price("000001", day, 999, source="akshare")
    assert data.get_macro_snapshot(DAY) == then
    assert all(data.get_macro_snapshot("2020-01-01")[k] is None for k in FIELDS)
    assert data._MACRO_CACHE == {}


def test_live_history_live_keeps_cache_and_archives_only_real_fetches(macro, monkeypatch):
    data, store = macro
    import utils.market_data_provider as provider

    ak = Mock()
    ak.bond_china_yield.return_value = pd.DataFrame({"10Y": [3.0]})
    ak.fx_spot_quote.return_value = pd.DataFrame([["USD", 7.0]])
    ak.stock_hsgt_fund_flow_summary_em.return_value = pd.DataFrame([[0] * 5 + [2], [0] * 5 + [3]])
    monkeypatch.setitem(sys.modules, "akshare", ak)
    bars = Mock(return_value=pd.DataFrame({"Close": [101.0, 102.0]}))
    monkeypatch.setattr(provider, "get_history_data", bars)
    empty = data.get_macro_snapshot(DAY)
    ak.bond_china_yield.assert_not_called()
    bars.assert_not_called()
    live = data.get_macro_snapshot()
    assert live["north_flow"] == 5 and live["cn_10y_bond"] == 3
    cache = data._MACRO_CACHE.copy()
    assert data.get_macro_snapshot(DAY) == empty
    assert all(empty[k] is None for k in FIELDS)
    assert data._MACRO_CACHE == cache
    assert data.get_macro_snapshot() == live
    bars.assert_called_once()
    ak.bond_china_yield.assert_called_once()
    ak.fx_spot_quote.assert_called_once()
    ak.stock_hsgt_fund_flow_summary_em.assert_called_once()
    rows = store.conn.execute("SELECT observed_at, cn_10y_bond, usdcny, north_flow FROM macro_observations").fetchall()
    assert len(rows) == 1 and rows[0][0].endswith("+08:00") and rows[0][1:] == (3, 7, 5)


@pytest.mark.parametrize("reply,expected", [
    ({"as_of": DAY, "mode": "historical", "usdcny": 7.1}, 7.1),
    ({"as_of": DAY, "usdcny": 9.9}, None),
    ({"as_of": "2024-05-02", "mode": "historical", "usdcny": 9.9}, None),
])
def test_phone_only_accepts_requested_historical_response(macro, monkeypatch, reply, expected):
    import requests

    data, _ = macro
    monkeypatch.setattr(data, "RUNNING_ON_PHONE", True)
    monkeypatch.setenv("INVEST_SERVER_IP", "mock.invalid")
    http = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"success": True, "macro_data": reply}))
    monkeypatch.setattr(requests, "get", http)
    assert data.get_macro_snapshot(DAY)["usdcny"] == expected
    assert http.call_args.kwargs["params"] == {"as_of_date": DAY}
    assert http.call_count == 1 and data._MACRO_CACHE == {}


@pytest.mark.parametrize("module,context", [
    ("scripts.backtest_committee", "_patch_tools_to_date"),
    ("scripts.full_validation", "_pin_to_date_and_isolate"),
])
def test_backtest_agent_macro_tool_uses_pinned_date(macro, module, context):
    from agents import tools
    from json import loads

    manager = getattr(importlib.import_module(module), context)
    live_tool = tools.TOOL_IMPL["get_macro_snapshot"]
    with manager(DAY):
        snap = loads(tools.execute_tool_call("get_macro_snapshot", {}))
        assert snap["mode"] == "historical" and snap["as_of"] == DAY
        assert "error" in loads(tools.execute_tool_call("get_macro_snapshot", {"as_of_date": None}))
    assert tools.TOOL_IMPL["get_macro_snapshot"] is live_tool


def test_macro_api_validates_dates_and_keeps_live_default(macro, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import server

    data, _ = macro
    monkeypatch.delenv("INVEST_API_TOKEN", raising=False)
    from datetime import datetime
    monkeypatch.setattr(data, "_MACRO_CACHE", {"_ts": datetime.now(), "as_of": "live", "usdcny": 7.1})
    client = TestClient(server.app)
    url = "/api/stock/macro"
    assert client.get(url).json()["macro_data"]["as_of"] == "live"
    snap = client.get(url, params={"as_of_date": DAY}).json()["macro_data"]
    assert snap["mode"] == "historical" and snap["as_of"] == DAY and snap["usdcny"] is None
    for invalid in ("", "2024-02-30", "2024-05-01T12:00:00"):
        assert client.get(url, params={"as_of_date": invalid}).status_code == 422
