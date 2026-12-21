"""Exercise the Android comparison with a temporary phone ledger, never the PC account."""
from datetime import datetime, timedelta
from pathlib import Path
import json
import runpy
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from core.transaction_cost_portfolio import MODEL_KEY, ROUTE_B_MODEL_KEY
from utils.safe_persistence import atomic_write_json

TEST_SYMBOL = "699991"


def test_imported_close_expires_at_next_week_open(tmp_path):
    src = Path(__file__).resolve().parents[1] / "app/openinvest-core/src/main/python_android/phone_engine.py"
    imported = runpy.run_path(str(src))["_imported_plan_between_weeks"]
    path = tmp_path / "ashare_allocation_state.json"
    mode = "active_profit"
    plan = dict(model=ROUTE_B_MODEL_KEY, account="real", revision="abc",
                trading_mode=mode, week=[2026, 51])
    state = dict(model=ROUTE_B_MODEL_KEY, accounts={"real": plan})

    def read(timestamp):
        return imported(path, ROUTE_B_MODEL_KEY, mode, datetime.fromisoformat(timestamp + "+08:00"))

    atomic_write_json(path, state)
    assert read("2026-12-18T16:00") is None
    state["desktop_import_revision"] = "abc"
    atomic_write_json(path, state)
    assert read("2026-12-18T14:55") is None
    assert read("2026-12-18T16:00") == plan
    assert read("2026-12-20T09:30") == plan
    assert read("2026-12-21T09:29") == plan
    assert read("2026-12-21T09:30") is None
    assert read("2026-12-21T12:30") is None
    plan["revision"] = "different"
    atomic_write_json(path, state)
    assert read("2026-12-18T16:00") is None


@pytest.fixture
def phone(tmp_path, monkeypatch):
    src = Path(__file__).resolve().parents[1] / "app/openinvest-core/src/main/python_android/phone_engine.py"
    compare = runpy.run_path(str(src))["get_route_b_vs_p7_comparison_local"]
    ledger = Mock()
    ledger.list_holdings.return_value = [
        dict(symbol=TEST_SYMBOL, units=1000, market="a", cost=10),
        dict(symbol="699992", units=3000, market="a", cost=20),
    ]
    ledger.list_trades.return_value = []
    cfg = dict(ashare_allocation_model=ROUTE_B_MODEL_KEY, ashare_shadow_model=MODEL_KEY)
    monkeypatch.setitem(compare.__globals__, "_INITIALIZED", True)
    monkeypatch.setitem(compare.__globals__, "_DATA_DIR", tmp_path)
    monkeypatch.setitem(compare.__globals__, "_open_ledger", lambda: ledger)
    monkeypatch.setitem(compare.__globals__, "_load_config_dict", lambda: cfg)
    monkeypatch.setitem(compare.__globals__, "_load_real_stocks_and_summary",
                        lambda *_: (cfg, [], [], 7600, 0, 100000))
    return lambda: json.loads(compare()), ledger, cfg


def test_no_synthetic_holdings_when_shadow_unavailable(phone, tmp_path):
    compare, ledger, cfg = phone
    assert compare()["can_start"]
    for state in [dict(initialized=True, invalidated_reason="reset"), dict(initialized=False),
                  dict(initialized=True, shadow_holdings=[], primary_model=MODEL_KEY)]:
        atomic_write_json(tmp_path / "shadow_p7_ab_tracker.json", state)
        out = compare()
        assert out["success"] and not out["initialized"]
        assert not out["holding_diffs"] and not out["daily_curve"]
    cfg["ashare_allocation_model"] = MODEL_KEY
    assert not compare()["can_start"]
    ledger.list_holdings.assert_not_called()


@pytest.mark.parametrize("held,target,sold", [(1000, 800, 0), (900, 800, 100),
                                             (800, 800, 200), (0, 0, 1000)])
def test_real_and_shadow_progress_uses_fills_not_alerts(phone, tmp_path, held, target, sold):
    compare, ledger, _ = phone
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    ticker = TEST_SYMBOL
    ledger.list_holdings.return_value[0]["units"] = held
    ledger.list_trades.return_value = [
        dict(symbol=ticker, direction="SELL", units=sold, ts=now.isoformat()),
        dict(symbol=ticker, direction="SELL", units=500, ts=(now - timedelta(days=2)).isoformat()),
    ]
    atomic_write_json(tmp_path / "shadow_p7_ab_tracker.json", dict(
        initialized=True, initial_equity=100000, shadow_cash=70000,
        shadow_holdings=[dict(symbol=ticker, units=700)],
        shadow_trades=[dict(symbol=ticker, direction="SELL", units=300,
                            ts=now.isoformat(), source="shadow_p7")],
    ))
    for prefix, account, model, goal in [("ashare_", "real", ROUTE_B_MODEL_KEY, target),
                                         ("shadow_p7_", "shadow_p7", MODEL_KEY, 700)]:
        remaining = goal - held if account == "real" else 0
        plan = dict(account=account, model=model, created_at=now.isoformat(),
                    week=list(now.isocalendar()[:2]),
                    orders={ticker: dict(initial_units=1000, target_units=goal, remaining_units=remaining)})
        atomic_write_json(tmp_path / (prefix + "allocation_state.json"), dict(accounts={account: plan}))
    result = compare()
    row = next(r for r in result["holding_diffs"] if r["symbol"] == ticker)
    assert row["live_units"] == held and row["shadow_units"] == 700
    assert row["live_progress"] == dict(target_units=target, executed_units=-sold)
    assert row["shadow_progress"] == dict(target_units=700, executed_units=-300)
    assert 0 <= row["shadow_weight_pct"] <= 100
    assert ("已清仓" in row["explanation"]) == (held == 0)
    ledger.list_holdings.return_value[0]["units"] += 100
    adjusted = next(r for r in compare()["holding_diffs"] if r["symbol"] == ticker)
    assert adjusted["live_progress"] is None
