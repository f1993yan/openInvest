from __future__ import annotations

import json
import multiprocessing
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from core.transaction_cost_portfolio import ROUTE_B_MODEL_KEY
from jobs import market_monitor_parallel as par, market_monitor_runtime as runtime


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    from backend import server
    from services import ashare_allocation
    from utils import akshare_data

    monkeypatch.setenv("INVEST_COMMITTEE_MODE", "algorithm_only")
    monkeypatch.setattr(ashare_allocation, "active_model_key", lambda: ROUTE_B_MODEL_KEY)
    monkeypatch.setattr(par, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(par, "STATE_PATH", tmp_path / "factor.json")
    par.CONFIG_PATH.write_text("{}")
    par.STATE_PATH.write_text(json.dumps(dict(model=par.E30_MODEL_KEY, targets_effective_at="v1")))
    syms = ["600886", "002242"]
    stocks = [dict(symbol=s, market="a") for s in syms]
    factors = {s: dict(symbol=s, model_key=par.E30_MODEL_KEY, target_revision="v1",
                       low_confidence=True, eligible=False, reason="eligibility_gate_failed;frozen")
               for s in syms}
    histories = {s: pd.DataFrame({"Close": [8.0, 9.0]}) for s in syms}
    monkeypatch.setattr(par, "_version", lambda: 1)
    monkeypatch.setattr(akshare_data, "get_history_data", lambda s, period: histories[s].copy())
    monkeypatch.setattr(server, "_behavioral_universe_rows", lambda *a, **kw: stocks)
    monkeypatch.setattr(par, "_worker_results", lambda tasks: {
        s: SimpleNamespace(symbol=s, elapsed=0.1) for s in reversed(tasks)
    })
    req = server.CommitteeRequest(symbol=syms[0], behavioral_factor=factors[syms[0]])
    return stocks, factors, histories, req


def test_round_results_consumed_once_in_caller_order(snapshot):
    stocks, factors, histories, req = snapshot
    batch = par.prepare_round(stocks, factors, histories, ROUTE_B_MODEL_KEY)
    assert list(batch.ready) == ["002242", "600886"]
    assert batch.take(req).symbol == "600886"
    assert batch.take(req) is None
    assert (batch.used, batch.repairs_saved) == (1, 1)
    assert list(batch.ready) == ["002242"]


@pytest.mark.parametrize("change", ["revision", "model", "missing", "duplicate", "mode"])
def test_invalid_round_never_starts_workers(snapshot, monkeypatch, change):
    stocks, factors, histories, _ = snapshot
    launch = MagicMock()
    monkeypatch.setattr(par, "_worker_results", launch)
    if change == "revision":
        factors["600886"]["target_revision"] = "different"
    elif change == "model":
        par.STATE_PATH.write_text("{}")
    elif change == "missing":
        histories.pop("002242")
    elif change == "duplicate":
        stocks.append(stocks[0])
    else:
        monkeypatch.setenv("INVEST_COMMITTEE_MODE", "llm")
    assert par.prepare_round(stocks, factors, histories, ROUTE_B_MODEL_KEY) is None
    launch.assert_not_called()


def test_insufficient_history_uses_ordinary_call(snapshot, monkeypatch):
    from backend import server
    from jobs import market_monitor_quotes as quotes
    stocks, factors, histories, req = snapshot
    factors["600886"]["reason"] = "insufficient_history"
    batch = par.prepare_round(stocks, factors, histories, ROUTE_B_MODEL_KEY)
    assert list(batch.ready) == ["002242"]
    direct = MagicMock()
    monkeypatch.setattr(server, "run_committee_direct", direct)
    quotes.call_committee("600886", "", "a", 0, 0, 10, 100, 100, [],
                          behavioral_factor=factors[req.symbol], round_analysis=batch)
    assert direct.call_count == 1 and direct.call_args.kwargs == {}
    assert batch.repairs_saved == 0


@pytest.mark.parametrize("change", ["state", "config", "quote_history", "other_history",
                                    "holdings", "factor", "activation"])
def test_changed_input_falls_back_before_decision(snapshot, monkeypatch, change):
    from backend import server
    from utils import akshare_data
    stocks, factors, histories, req = snapshot
    batch = par.prepare_round(stocks, factors, histories, ROUTE_B_MODEL_KEY)
    if change == "state":
        par.STATE_PATH.write_text("{}")
    elif change == "config":
        par.CONFIG_PATH.write_text('{"watchlist":[]}')
    elif change in {"quote_history", "other_history"}:
        changed = req.symbol if change == "quote_history" else "002242"
        monkeypatch.setattr(akshare_data, "get_history_data",
                            lambda s, period: histories[s] + int(s == changed))
        if change == "other_history":
            monkeypatch.setattr(par, "_version", lambda: 2)
    elif change == "holdings":
        monkeypatch.setattr(server, "_behavioral_universe_rows", lambda *a, **kw: stocks[:1])
    elif change == "activation":
        batch.state["pending_target_update"] = {"targets_effective_at": "2000-01-01T09:30+08:00"}
        par.STATE_PATH.write_text(json.dumps(batch.state))
    else:
        req.behavioral_factor["reason"] = "insufficient_history"
    assert batch.take(req) is None
    assert batch.used == batch.repairs_saved == 0


def test_pool_failure_or_timeout_does_not_discard_finished_results(monkeypatch):
    ctx = MagicMock()
    pool = ctx.Pool.return_value.__enter__.return_value
    failed, late, done = MagicMock(), MagicMock(), MagicMock()
    failed.get.side_effect = RuntimeError("worker failed")
    late.get.side_effect = multiprocessing.TimeoutError()
    done.get.return_value = SimpleNamespace(symbol="600886")
    pool.apply_async.side_effect = [failed, late, done]
    monkeypatch.setattr(multiprocessing, "get_context", lambda mode: ctx)
    results = par._worker_results({"000001": None, "000002": None, "600886": None})
    ctx.Pool.assert_called_once_with(4)
    assert list(results) == ["600886"]
    ctx.Pool.side_effect = OSError()
    assert par._worker_results({"000001": None}) == {}


def test_elapsed_target_is_observational_and_errors_are_logged(monkeypatch, caplog):
    clock = iter([0, 200, 241])
    monkeypatch.setattr(runtime, "time", SimpleNamespace(perf_counter=lambda: next(clock)))

    def fail(timing):
        timing.enter("final_recheck")
        raise ValueError("failure")

    monkeypatch.setattr(runtime, "_run_monitor_round", fail)
    with pytest.raises(ValueError, match="failure"):
        runtime.run_monitor_round()
    line = next(r.message for r in caplog.records if "monitor_round_timing " in r.message)
    data = json.loads(line.split("monitor_round_timing ")[1])
    assert data["stages_s"] == {"setup": 200, "final_recheck": 41}
    assert data["status"] == "error" and not data["under_target"]
    assert data["total_s"] == 241 and data["target_s"] == 240
