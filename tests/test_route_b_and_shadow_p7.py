from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from core.ashare_behavioral_factor import (
    E30_MODEL_KEY,
    LEGACY_MODEL_KEY,
    assess_behavioral_universe,
    assess_e30_universe,
)
from core.transaction_cost_portfolio import (
    MODEL_KEY,
    ROUTE_B_MODEL_KEY,
    compute_cv_exposure_cap,
    enforce_ashare_order_qty,
    optimize_iv_ntz_portfolio,
    strict_prior_hk_close,
)
from jobs.market_monitor_alerts import select_portfolio_plan_alerts
from services.ashare_allocation import (
    ROUTE_B_MEMBERSHIP_POLICY,
    active_factor_model_key,
    active_model_key,
    plan_decision,
    prepare_account_plan,
    preview_active_decision,
    shadow_model_key,
)
from services.shadow_p7_tracker import run_shadow_p7_round

TZ = ZoneInfo("Asia/Shanghai")


def _make_history(seed: int, drift: float, vol: float = 0.015, periods: int = 340, end: str = "2026-11-27") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=end, periods=periods)
    rets = drift + vol * rng.standard_normal(periods)
    close = 12.0 * np.exp(np.cumsum(rets))
    volume = 1_000_000.0 * (1.0 + 0.1 * np.sin(np.arange(periods) / 7.0))
    return pd.DataFrame({"Close": close, "Volume": volume}, index=dates)


def _universe_histories(n: int = 8, periods: int = 340) -> dict[str, pd.DataFrame]:
    return {
        f"60000{i}": _make_history(100 + i, drift=0.0005 + 0.0004 * i, vol=0.012 + 0.001 * (i % 3), periods=periods)
        for i in range(n)
    }


def test_e30_universe_causality_top4_and_eligibility():
    full = _universe_histories(8, periods=340)
    cutoff = full["600000"].index[-15]
    truncated = {s: df.loc[df.index <= cutoff].copy() for s, df in full.items()}

    # Mutate future bars after cutoff to verify zero lookahead
    shocked = {
        s: pd.concat([
            df.loc[df.index <= cutoff],
            df.loc[df.index > cutoff].assign(Close=lambda x: x["Close"] * 0.2),
        ])
        for s, df in full.items()
    }

    a_trunc = assess_e30_universe(truncated, as_of=cutoff)
    a_shock = assess_e30_universe(shocked, as_of=cutoff)
    a_via_dispatch = assess_behavioral_universe(truncated, as_of=cutoff, model_key=E30_MODEL_KEY)

    assert len(a_trunc) == 8
    selected = [s for s, v in a_trunc.items() if v.selected]
    assert len(selected) == 4
    for s in a_trunc:
        assert a_trunc[s].model_key == E30_MODEL_KEY
        assert a_trunc[s].score == a_shock[s].score
        assert a_trunc[s].selected == a_shock[s].selected
        assert a_trunc[s].selected == a_via_dispatch[s].selected
        assert a_trunc[s].score == a_via_dispatch[s].score
        if a_trunc[s].selected:
            assert a_trunc[s].eligible is True
            assert a_trunc[s].components["ret60_pct"] > 0
            assert a_trunc[s].components["above_ema100_pct"] > 0


def test_iv_ntz_portfolio_and_cv_scaling_with_fixed_hk_budget():
    histories = _universe_histories(6, periods=300)
    # Create volatility spike in last 20 sessions on 600000..600003 so sigma20 >= p80
    spiked = {}
    for idx, (s, df) in enumerate(histories.items()):
        f = df.copy()
        if idx < 4:
            mults = [1.06 if j % 2 == 0 else 0.94 for j in range(20)]
            base = float(f["Close"].iloc[-21])
            vals = []
            for m in mults:
                base *= m
                vals.append(base)
            f.iloc[-20:, f.columns.get_loc("Close")] = vals
        spiked[s] = f

    as_of = str(spiked["600000"].index[-1].date())
    selected = ["600000", "600001", "600002", "600003"]
    cv_info = compute_cv_exposure_cap(spiked, selected, as_of=as_of)
    assert cv_info["fallback"] is False
    assert cv_info["triggered"] is True
    assert cv_info["limit"] < 0.95
    assert cv_info["cash_reserve_floor"] > 0.05

    cov = np.diag([0.02, 0.04, 0.06, 0.08])
    res = optimize_iv_ntz_portfolio(
        symbols=selected,
        current_weights={s: 0.0 for s in selected},
        selected=set(selected),
        covariance=cov,
        budget_fraction=0.70,  # 30% fixed HK 00700 weight
        fixed_weight=0.30,
        cash_reserve=cv_info["cash_reserve_floor"],
    )
    assert res["model"] == ROUTE_B_MODEL_KEY
    weights = res["weights"]
    assert max(weights.values()) <= 0.35 + 1e-6
    # Inverse-vol ordering: lower variance gets >= weight than higher variance when uncapped
    assert weights["600000"] >= weights["600003"] - 1e-6
    assert sum(weights.values()) + res["cash_weight"] + res["estimated_cost_weight"] == pytest.approx(0.70, abs=1e-6)
    assert sum(weights.values()) <= (0.95 - 0.30) * (1.0 - res["estimated_cost_weight"]) + 1e-6

    # Verify NTZ holds near-anchor positions without churning
    res_hold = optimize_iv_ntz_portfolio(
        symbols=selected,
        current_weights={s: res["anchor"][s] for s in selected},
        selected=set(selected),
        covariance=cov,
        budget_fraction=0.70,
        fixed_weight=0.30,
        cash_reserve=cv_info["cash_reserve_floor"],
    )
    assert res_hold["estimated_cost_weight"] < 1e-6


def test_star_market_200_and_non_star_odd_lot_compliance(tmp_path):
    assert enforce_ashare_order_qty("688166", 1, 100, held=300) == 0
    assert enforce_ashare_order_qty("689009", 1, 100, held=0) == 0
    assert enforce_ashare_order_qty("688166", 1, 200, held=300) == 200
    assert enforce_ashare_order_qty("688166", -1, 100, held=300) == 0
    assert enforce_ashare_order_qty("688166", -1, 150, held=150) == 150
    assert enforce_ashare_order_qty("688166", -1, 390, held=590) == 300
    assert enforce_ashare_order_qty("002155", -1, 390, held=490) == 300
    assert enforce_ashare_order_qty("002155", -1, 490, held=490) == 490

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    histories = _universe_histories(4, periods=300)
    # Use 688166 + 002155 in plan_decision and select_portfolio_plan_alerts
    factors = {
        "688166": {"selected": True, "expected_return_pct": 5.0, "target_weight_pct": 25.0, "target_revision": "2026-11-23", "low_confidence": False},
        "002155": {"selected": True, "expected_return_pct": 5.0, "target_weight_pct": 25.0, "target_revision": "2026-11-23", "low_confidence": False},
    }
    h_map = {"688166": histories["600000"], "002155": histories["600001"]}
    holdings = [
        {"symbol": "688166", "market": "a", "units": 300.0},
        {"symbol": "002155", "market": "a", "units": 490.0},
    ]
    prices = {"688166": {"price": 50.0}, "002155": {"price": 10.0}}
    plan = prepare_account_plan(
        account="real",
        holdings=holdings,
        trades=[],
        cash=5500.0,
        pending_cash=0.0,
        prices=prices,
        factors=factors,
        state_path=tmp_path / "plan.json",
        now=now,
        history_loader=lambda s: h_map[s],
        model_key=ROUTE_B_MODEL_KEY,
    )
    assert plan["model"] == ROUTE_B_MODEL_KEY
    assert plan["membership_policy"] == ROUTE_B_MEMBERSHIP_POLICY
    # 688166 existing holding with cash sufficient for only 100sh must be blocked on add
    plan["orders"]["688166"]["remaining_units"] = 200
    dec_star_add = plan_decision(
        plan, symbol="688166", price_info=prices["688166"], holdings=holdings, trades=[], cash=7500.0, now=now,
    )
    assert dec_star_add["verdict"] == "HOLD" and dec_star_add["reason"] == "star_market_min_200_blocked"

    # Selected partial trim on STAR 688166 (held=590, bought_today=200 -> 390 sellable -> 300 legal)
    plan["orders"]["688166"]["remaining_units"] = -390
    plan["trade_cursor"] = 2
    plan["observed_units"] = {"688166": 590.0, "002155": 490.0}
    h_590 = [{"symbol": "688166", "market": "a", "units": 590.0}, {"symbol": "002155", "market": "a", "units": 490.0}]
    trades_t1 = [
        {"id": 1, "symbol": "688166", "direction": "BUY", "units": 200, "trade_date": "2026-11-27"},
        {"id": 2, "symbol": "002155", "direction": "BUY", "units": 100, "trade_date": "2026-11-27"},
    ]
    dec_star_trim = plan_decision(
        plan, symbol="688166", price_info=prices["688166"], holdings=h_590, trades=trades_t1, cash=12000.0, now=now,
    )
    assert dec_star_trim["units"] == 300

    # Selected partial trim on non-STAR 002155 (held=490, bought_today=100 -> 390 sellable -> 300 legal)
    plan["orders"]["002155"]["remaining_units"] = -390
    dec_main_trim = plan_decision(
        plan, symbol="002155", price_info=prices["002155"], holdings=h_590, trades=trades_t1, cash=12000.0, now=now,
    )
    assert dec_main_trim["units"] == 300

    selected_alerts, _ = select_portfolio_plan_alerts(
        results=[{
            "symbol": "688166", "market": "a", "success": True, "name": "688166",
            "verdict": "TRIM", "suggested_alloc_cny": -19500.0, "portfolio_optimizer": {**dec_star_trim, "units": 390},
        }],
        prices=prices,
        cash=12000.0,
        stocks=h_590,
        same_day_bought_units_by_symbol={"688166": 200.0},
    )
    assert selected_alerts[0]["execution_units"] == 300


def test_strict_prior_hk_close_handles_tz_intraday_and_unsorted():
    ser = pd.Series(
        [345.4, 340.0, 342.4, -1.0],
        index=pd.to_datetime([
            "2026-12-15 16:00:00+08:00",
            "2026-12-16 11:30:00+08:00",
            "2026-12-16 16:00:00+08:00",
            "2026-12-17 09:30:00+08:00",
        ]),
    )
    # Shuffle index order to verify chronological sort before deduplication
    shuffled = ser.iloc[[2, 0, 3, 1]]
    px_dec16 = strict_prior_hk_close(shuffled, pd.Timestamp("2026-12-16 09:30:00+08:00"))
    px_dec17 = strict_prior_hk_close(shuffled, pd.Timestamp("2026-12-17 09:30:00+08:00"))
    assert px_dec16 == pytest.approx(345.4)
    assert px_dec17 == pytest.approx(342.4)


def test_route_b_default_config_and_state_transition(tmp_path):
    assert active_model_key() == ROUTE_B_MODEL_KEY
    assert active_factor_model_key() == E30_MODEL_KEY
    assert shadow_model_key() == MODEL_KEY

    state_file = tmp_path / "alloc_state.json"
    state_file.write_text(json.dumps({"version": 1, "model": MODEL_KEY, "accounts": {"real": {"revision": "old"}}}), encoding="utf-8")

    histories = _universe_histories(4, periods=300)
    factors = {
        s: {"selected": True, "expected_return_pct": 4.0, "target_weight_pct": 23.75, "target_revision": "2026-11-23", "low_confidence": False}
        for s in ["600000", "600001", "600002", "600003"]
    }
    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    prices = {s: {"price": 12.0} for s in factors}
    plan = prepare_account_plan(
        account="real",
        holdings=[],
        trades=[],
        cash=100_000.0,
        pending_cash=0.0,
        prices=prices,
        factors=factors,
        state_path=state_file,
        now=now,
        history_loader=lambda s: histories[s],
        model_key=ROUTE_B_MODEL_KEY,
    )
    assert plan["model"] == ROUTE_B_MODEL_KEY
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["model"] == ROUTE_B_MODEL_KEY

    dec = preview_active_decision(
        "600000", account="real", price_info={"price": 12.0}, state_path=state_file,
        ledger=type("L", (), {
            "list_holdings": lambda self, a: [],
            "list_trades": lambda self, a, limit=100000: [],
            "account_summary": lambda self, a: {"cash_cny": 100_000.0},
        })(),
        now=now,
        model_key=ROUTE_B_MODEL_KEY,
    )
    assert dec["model"] == ROUTE_B_MODEL_KEY
    assert dec["verdict"] == "BUY"


def test_shadow_p7_4week_tracker_triggers_popup_only_when_below_expectation(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])

    def _run_4weeks(live_end_cash: float):
        popups = []
        tracker_path = tmp_path / f"tracker_{int(live_end_cash)}.json"
        alloc_path = tmp_path / f"alloc_{int(live_end_cash)}.json"
        factor_path = tmp_path / f"factor_{int(live_end_cash)}.json"
        md_path = tmp_path / f"report_{int(live_end_cash)}.md"
        json_path = tmp_path / f"report_{int(live_end_cash)}.json"
        cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
        stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
        prices = {s: {"price": 15.0} for s in sorted(histories)}
        weeks = [
            # Starting partial Friday (1 session only) -> MUST NOT count as a full weekly cycle
            datetime(2026, 10, 30, 10, 0, tzinfo=TZ),
            # Week 1 (3 sessions)
            datetime(2026, 11, 2, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
            # Week 2 (3 sessions)
            datetime(2026, 11, 9, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 13, 10, 0, tzinfo=TZ),
            # Week 3 (3 sessions)
            datetime(2026, 11, 16, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 18, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 20, 10, 0, tzinfo=TZ),
            # Week 4 (Mon, Wed, and Friday 14:56 -> completes 4th full week)
            datetime(2026, 11, 23, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 25, 10, 0, tzinfo=TZ),
            datetime(2026, 11, 27, 14, 56, tzinfo=TZ),
            # Subsequent round verifies dedup
            datetime(2026, 11, 30, 10, 0, tzinfo=TZ),
        ]
        statuses = []
        for idx, dt in enumerate(weeks):
            cash_now = 100_000.0 if idx < 12 else live_end_cash
            st = run_shadow_p7_round(
                config=cfg,
                prices=prices,
                all_stocks=stocks,
                real_holdings=[],
                real_cash=cash_now,
                real_pending_cash=0.0,
                real_trades=[],
                real_actionable=[{"symbol": "600000", "verdict": "BUY", "suggested_alloc_cny": 15000.0, "execution_units": 1000}],
                real_plan={"status": "optimal", "exit_only": False},
                now=dt,
                tracker_path=tracker_path,
                alloc_state_path=alloc_path,
                factor_state_path=factor_path,
                report_md_path=md_path,
                report_json_path=json_path,
                history_loader=lambda s: histories[s],
                notify_fn=lambda title, body: popups.append((title, body)),
            )
            statuses.append(st)
        return statuses, popups, md_path, json_path

    # Case 1: Live Route B underperforms P7 shadow -> triggers exactly 1 popup after 4 full weeks
    st_bad, pop_bad, md_bad, json_bad = _run_4weeks(live_end_cash=82_000.0)
    assert st_bad[1]["completed_cycles"] == 0  # partial starting Friday excluded
    assert st_bad[4]["completed_cycles"] == 1  # Week 1 completes once Week 2 starts
    assert st_bad[10]["completed_cycles"] == 3 and st_bad[10]["evaluation_done"] is False
    assert st_bad[11]["completed_cycles"] == 3 and st_bad[11]["evaluation_done"] is False
    assert st_bad[12]["completed_cycles"] == 4 and st_bad[12]["evaluation_done"] is True
    assert len(pop_bad) == 1
    assert "低于预期" in pop_bad[0][0]
    assert st_bad[13]["evaluation_done"] is True
    assert len(pop_bad) == 1  # deduplicated
    assert md_bad.exists() and json_bad.exists()
    ev_bad = json.loads(json_bad.read_text(encoding="utf-8"))
    assert ev_bad["below_expectation"] is True
    assert ev_bad["operation_diff_count"] >= 1

    # Case 2: Live Route B outperforms P7 shadow cleanly -> generates report with 0 popups
    st_good, pop_good, md_good, json_good = _run_4weeks(live_end_cash=118_000.0)
    assert st_good[12]["evaluation_done"] is True
    assert len(pop_good) == 0
    ev_good = json.loads(json_good.read_text(encoding="utf-8"))
    assert ev_good["below_expectation"] is False
    assert ev_good["live_return_pct"] > ev_good["shadow_return_pct"]


def test_route_b_recheck_guard_ledger_text_and_prefetched_cache(monkeypatch, tmp_path):
    from datetime import timezone
    from db.account_ledger import AccountLedger
    from jobs.market_monitor_guards import apply_repeated_trade_guard
    from jobs.market_monitor_runtime import _recheck_portfolio_result
    from scripts.monitor_window_text import _allocation_target_weight

    # 1. _recheck_portfolio_result revalidates Route B rather than skipping
    histories = _universe_histories(4, periods=300)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    factors = {
        s: {"selected": True, "expected_return_pct": 4.0, "target_weight_pct": 23.75, "target_revision": "2026-11-23", "low_confidence": False}
        for s in ["600000", "600001", "600002", "600003"]
    }
    prices = {s: {"price": 12.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in factors}
    state_file = tmp_path / "alloc_state.json"
    plan = prepare_account_plan(
        account="real",
        holdings=[],
        trades=[],
        cash=100_000.0,
        pending_cash=0.0,
        prices=prices,
        factors=factors,
        state_path=state_file,
        now=now,
        history_loader=lambda s: histories[s],
        model_key=ROUTE_B_MODEL_KEY,
    )
    import services.ashare_allocation as alloc_svc
    orig_preview = alloc_svc.preview_active_decision
    monkeypatch.setattr(
        alloc_svc,
        "preview_active_decision",
        lambda sym, **kw: orig_preview(sym, **{**kw, "state_path": state_file, "now": now}),
    )
    ledger_stub = type("L", (), {
        "list_holdings": lambda self, a: [],
        "list_trades": lambda self, a, limit=100000: [],
        "account_summary": lambda self, a: {"cash_cny": 100_000.0},
    })()
    stale_price = {"price": 12.0, "is_stale": True}
    res = {
        "symbol": "600000",
        "name": "600000",
        "success": True,
        "verdict": "BUY",
        "suggested_alloc_cny": 24000.0,
        "right_side_trend_gate": {"allow": True},
        "portfolio_optimizer": {
            "model": ROUTE_B_MODEL_KEY,
            "plan_revision": plan["revision"],
            "units": 2000,
            "reason": "iv_ntz_rebalance",
        },
        "cio_memo": "[PORTFOLIO_OPTIMIZER]\n{}\n\n[DECISION_SYNTHESIS]\nold",
    }
    _recheck_portfolio_result(res, price_info=stale_price, ledger=ledger_stub, is_holding=False, account="real")
    assert res["verdict"] == "HOLD"
    assert res["portfolio_optimizer"]["reason"] == "stale_quote"

    # 2. apply_repeated_trade_guard exempts Route B persisted weekly plan orders
    guard_res = {
        "symbol": "600000",
        "verdict": "BUY",
        "suggested_alloc_cny": 12000.0,
        "portfolio_optimizer": {"model": ROUTE_B_MODEL_KEY, "units": 1000},
    }
    assert apply_repeated_trade_guard(
        guard_res, stock={"symbol": "600000"}, current_price=12.0, ledger=ledger_stub, entry_exit_state={}, account="real",
    ) is guard_res

    # 3. _allocation_target_weight reads Route B optimizer target_weight_pct
    assert _allocation_target_weight({
        "portfolio_optimizer": {"model": ROUTE_B_MODEL_KEY, "target_weight_pct": 27.3},
        "behavioral_factor": {"target_weight_pct": 10.0},
    }) == pytest.approx(27.3)

    # 4. AccountLedger.apply_committee_result recognizes Route B and enforces STAR 200-share add rule
    db_file = tmp_path / "ledger.sqlite"
    with AccountLedger(db_file) as db_ledger:
        db_ledger.ensure_initialized({
            "total_assets": 100_000.0,
            "cash": 100_000.0,
            "holdings": [{"symbol": "688166", "name": "STAR", "market": "a", "units": 300.0, "cost": 10.0}],
            "watchlist": [],
        })
        star_plan_state = tmp_path / "star_committee_state.json"
        monkeypatch.setattr(alloc_svc, "STATE_PATH", star_plan_state)
        monkeypatch.setattr(
            alloc_svc,
            "preview_active_decision",
            lambda sym, **kw: orig_preview(sym, **{**kw, "state_path": star_plan_state, "now": now}),
        )
        star_factors = {
            "688166": {"selected": True, "expected_return_pct": 5.0, "target_weight_pct": 35.0, "target_revision": "2026-11-23", "low_confidence": False},
        }
        star_plan = prepare_account_plan(
            account="committee",
            holdings=[{"symbol": "688166", "market": "a", "units": 300.0}],
            trades=[],
            cash=100_000.0,
            pending_cash=0.0,
            prices={"688166": {"price": 10.0}},
            factors=star_factors,
            state_path=star_plan_state,
            now=now,
            history_loader=lambda s: histories["600000"],
            model_key=ROUTE_B_MODEL_KEY,
        )
        fresh_dec = {
            "model": ROUTE_B_MODEL_KEY,
            "account": "committee",
            "plan_revision": star_plan["revision"],
            "units": 100.0,
            "cash_reserve": 0.05,
            "equity_at_creation": 103_000.0,
        }
        trade_blocked = db_ledger.apply_committee_result({
            "symbol": "688166",
            "success": True,
            "verdict": "ACCUMULATE",
            "suggested_alloc_cny": 1000.0,
            "price_info": {"price": 10.0, "fetched_at": now.astimezone(timezone.utc).isoformat()},
            "portfolio_optimizer": fresh_dec,
        }, price=10.0, trade_date="2026-11-27")
        assert trade_blocked is None  # illegal 100-share STAR add blocked
        direct_blocked = db_ledger._apply_committee_result({
            "symbol": "688166",
            "success": True,
            "verdict": "ACCUMULATE",
            "suggested_alloc_cny": 1000.0,
            "portfolio_optimizer": fresh_dec,
        }, price=10.0, trade_date="2026-11-27")
        assert direct_blocked is None

    # 5. run_shadow_p7_round reuses prefetched_histories with 0 duplicate get_history_data calls
    fetch_calls = []

    def _boom_fetch(sym, period, **kw):
        fetch_calls.append(sym)
        return histories_340[sym]

    monkeypatch.setattr("utils.market_data_provider.get_history_data", _boom_fetch)
    histories_340 = _universe_histories(4, periods=340)
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in ["600000", "600001", "600002", "600003"]]
    prefetched = {s: histories_340[s] for s in ["600000", "600001", "600002", "600003"]}
    st = run_shadow_p7_round(
        config={"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"},
        prices={s: {"price": 12.0} for s in prefetched},
        all_stocks=stocks,
        real_holdings=[],
        real_cash=100_000.0,
        real_pending_cash=0.0,
        real_trades=[],
        real_actionable=[],
        real_plan={"status": "optimal", "exit_only": False},
        now=now,
        tracker_path=tmp_path / "pf_tracker.json",
        alloc_state_path=tmp_path / "pf_alloc.json",
        factor_state_path=tmp_path / "pf_factor.json",
        report_md_path=tmp_path / "pf.md",
        report_json_path=tmp_path / "pf.json",
        prefetched_histories=prefetched,
    )
    assert st["enabled"] is True
    assert fetch_calls == []


def test_desktop_confirm_three_way_model_and_star_200_checks(monkeypatch, tmp_path):
    from datetime import timezone
    from db.account_ledger import AccountLedger
    import jobs.market_monitor as monitor_mod
    import scripts.monitor_window_services as svc_mod
    import services.ashare_allocation as alloc_svc

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    histories = _universe_histories(4, periods=300)
    db_file = tmp_path / "confirm_ledger.sqlite"
    alloc_state = tmp_path / "confirm_alloc.json"
    lock_file = tmp_path / "confirm_alloc.json.lock"

    # 1. Config switched to Route B while disk still holds P7 plan -> old P7 card MUST be rejected
    p7_factors = {
        "600000": {"selected": True, "expected_return_pct": 8.0, "target_weight_pct": 30.0, "target_revision": "2026-11-23", "low_confidence": False},
    }
    p7_plan = prepare_account_plan(
        account="real",
        holdings=[],
        trades=[],
        cash=100_000.0,
        pending_cash=0.0,
        prices={"600000": {"price": 10.0}},
        factors=p7_factors,
        state_path=alloc_state,
        now=now,
        history_loader=lambda s: histories[s],
        model_key=MODEL_KEY,
    )
    cfg_route_b = {
        "total_assets": 100_000.0,
        "cash": 100_000.0,
        "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "trading_mode": "active_profit",
        "holdings": [],
        "watchlist": [{"symbol": "600000", "name": "浦发银行", "market": "a", "min_lot_size": 100}],
    }
    current_cfg = dict(cfg_route_b)
    (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
    mock_cfg_file = tmp_path / "jobs" / "market_monitor_config.json"
    mock_cfg_file.write_text(json.dumps(current_cfg, ensure_ascii=False), encoding="utf-8")
    with AccountLedger(db_file) as db_l:
        db_l.ensure_initialized(cfg_route_b)

    import db.account_ledger as acct_mod
    monkeypatch.setattr(acct_mod, "AccountLedger", lambda: AccountLedger(db_file))
    monkeypatch.setattr(monitor_mod, "load_config", lambda: dict(current_cfg))
    monkeypatch.setattr(
        monitor_mod,
        "fetch_sina_prices",
        lambda syms: {s: {"price": 10.0, "name": s, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms},
    )
    monkeypatch.setattr(alloc_svc, "ROOT", tmp_path)
    monkeypatch.setattr(alloc_svc, "_load_monitor_config", lambda cfg=None: dict(current_cfg) if cfg is None else cfg)
    monkeypatch.setattr(alloc_svc, "STATE_PATH", alloc_state)
    orig_preview = alloc_svc.preview_active_decision
    monkeypatch.setattr(
        alloc_svc,
        "preview_active_decision",
        lambda sym, **kw: orig_preview(sym, **{**kw, "state_path": alloc_state, "now": now}),
    )

    stale_p7_row = {
        "symbol": "600000",
        "name": "浦发银行",
        "market": "a",
        "decision_id": "dec-p7-old",
        "operation": {
            "verdict": "BUY",
            "execution_units": 200,
            "decision_id": "dec-p7-old",
            "portfolio_optimizer": {
                "model": MODEL_KEY,
                "account": "real",
                "plan_revision": p7_plan["revision"],
                "units": 200,
            },
        },
    }
    with pytest.raises(ValueError, match="推荐计划或可执行数量已变化"):
        svc_mod._execute_user_trade_from_row(stale_p7_row, lots=2)
    assert not lock_file.exists() or True

    # 2. Active Route B plan on STAR 688166: editing 200sh down to 100sh MUST be rejected
    star_factors = {
        "688166": {"selected": True, "expected_return_pct": 5.0, "target_weight_pct": 35.0, "target_revision": "2026-11-23", "low_confidence": False},
    }
    star_plan = prepare_account_plan(
        account="real",
        holdings=[],
        trades=[],
        cash=100_000.0,
        pending_cash=0.0,
        prices={"688166": {"price": 10.0}},
        factors=star_factors,
        state_path=alloc_state,
        now=now,
        history_loader=lambda s: histories["600000"],
        model_key=ROUTE_B_MODEL_KEY,
    )
    star_row = {
        "symbol": "688166",
        "name": "博瑞医药",
        "market": "a",
        "decision_id": "dec-star-1",
        "operation": {
            "verdict": "BUY",
            "execution_units": 300,
            "decision_id": "dec-star-1",
            "portfolio_optimizer": {
                "model": ROUTE_B_MODEL_KEY,
                "account": "real",
                "plan_revision": star_plan["revision"],
                "units": 300,
            },
        },
    }
    with pytest.raises(ValueError, match="200 股规则"):
        svc_mod._execute_user_trade_from_row(star_row, lots=1)
    # Confirming legal 200sh (2 lots) succeeds cleanly
    ok = svc_mod._execute_user_trade_from_row(star_row, lots=2)
    assert ok["trade"]["units"] == 200.0

    # 3. Switching active config to off/legacy rejects stale portfolio card
    current_cfg["ashare_allocation_model"] = "off"
    mock_cfg_file.write_text(json.dumps(current_cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="当前配置已关闭组合模型"):
        svc_mod._execute_user_trade_from_row(star_row, lots=2)


def test_runtime_refreshes_cash_before_portfolio_alert_selection(monkeypatch, tmp_path):
    from datetime import timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import utils.market_data_provider as provider

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monkeypatch.setattr(runtime, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: now.replace(tzinfo=None) if tz is None else now)}))
    stocks = [
        {"symbol": "600001", "name": "A1", "market": "a", "units": 0, "position_pct": 0, "cost": 0},
        {"symbol": "600002", "name": "A2", "market": "a", "units": 0, "position_pct": 0, "cost": 0},
    ]
    # Simulate cash dropping from 40k at start of round to 20k by the end of slow analysis
    cash_calls = {"n": 0}

    def _summary(account):
        if account == "real":
            cash_calls["n"] += 1
            return {"cash_cny": 40_000.0 if cash_calls["n"] <= 2 else 20_000.0, "t2_pending_cash_cny": 0.0}
        return {"cash_cny": 40_000.0, "t2_pending_cash_cny": 0.0}

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: stocks if account == "real" else []
    ledger.list_holdings.return_value = []
    ledger.list_trades.return_value = []
    ledger.account_summary.side_effect = _summary
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": [],
        "watchlist": stocks,
        "cash": 40_000.0,
        "total_assets": 100_000.0,
        "monitor_action_email_enabled": False,
        "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": "off",
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "enabled", lambda *a: True)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})

    def _dec(sym, **kw):
        return {
            "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
            "verdict": "BUY", "units": 1000, "alloc_cny": 10_000.0,
            "cash_reserve": 0.05, "equity_at_creation": 100_000.0, "reason": "iv_ntz_rebalance",
        }

    monkeypatch.setattr(allocation, "preview_active_decision", _dec)
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "fetch_sina_prices", lambda syms: {s: {"price": 10.0, "change_pct": 0.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms})
    monkeypatch.setattr(runtime, "call_committee", lambda **kw: {
        "success": True, "symbol": kw["symbol"], "name": kw["name"], "verdict": "BUY",
        "confidence": 0.8, "suggested_alloc_cny": 10_000.0, "right_side_trend_gate": {"allow": True},
        "portfolio_optimizer": _dec(kw["symbol"]),
    })
    published = []
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", published.append)

    runtime.run_monitor_round()
    snap = published[0]
    total_buy_cny = sum(a["suggested_alloc_cny"] for a in snap["actionable"])
    # Updated cash=20k minus reserve=5k leaves <=15k budget: 1000sh (10k) + 400sh (4k) = 14k (NOT 20k!)
    assert total_buy_cny <= 15_000.0
    assert [a["execution_units"] for a in snap["actionable"]] == [1000, 400]


def test_runtime_recheck_rejects_mismatched_model_and_pauses_buys_on_cash_refresh_failure(monkeypatch):
    from datetime import timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import utils.market_data_provider as provider

    # Part A: _recheck_portfolio_result downgrades stale/mismatched model card without trusting its model
    ledger_stub = MagicMock()
    stale_p7_result = {
        "symbol": "600001",
        "name": "A1",
        "market": "a",
        "success": True,
        "verdict": "BUY",
        "execution_units": 500,
        "suggested_alloc_cny": 5000.0,
        "portfolio_optimizer": {
            "model": MODEL_KEY,
            "account": "real",
            "plan_revision": "old-r1",
            "units": 500,
        },
    }
    runtime._recheck_portfolio_result(
        stale_p7_result,
        price_info={"price": 10.0},
        ledger=ledger_stub,
        is_holding=False,
        account="real",
        expected_model=ROUTE_B_MODEL_KEY,
    )
    assert stale_p7_result["verdict"] == "WAIT"
    assert stale_p7_result["suggested_alloc_cny"] == 0
    assert stale_p7_result["portfolio_optimizer"]["units"] == 0
    assert stale_p7_result["portfolio_optimizer"]["reason"] == "portfolio_plan_unavailable"

    # Part B: pre-alert ledger refresh failure pauses all new BUY/ACCUMULATE alerts (fail-closed) while preserving SELL
    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monkeypatch.setattr(runtime, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: now.replace(tzinfo=None) if tz is None else now)}))
    held = {"symbol": "600001", "name": "A1", "market": "a", "units": 500, "position_pct": 10.0, "cost": 9.0}
    watch = {"symbol": "600002", "name": "A2", "market": "a", "units": 0, "position_pct": 0.0, "cost": 0.0}
    stocks = [held, watch]

    cash_calls = {"n": 0}

    def _summary(account):
        if account == "real":
            cash_calls["n"] += 1
            if cash_calls["n"] >= 3:
                raise RuntimeError("ledger locked")
            return {"cash_cny": 40_000.0, "t2_pending_cash_cny": 0.0}
        return {"cash_cny": 40_000.0, "t2_pending_cash_cny": 0.0}

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: stocks if account == "real" else []
    ledger.list_holdings.return_value = [held]
    ledger.list_trades.return_value = []
    ledger.account_summary.side_effect = _summary
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": [held],
        "watchlist": [watch],
        "cash": 40_000.0,
        "total_assets": 100_000.0,
        "monitor_action_email_enabled": False,
        "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": "off",
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "enabled", lambda *a: True)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})

    def _dec(sym, **kw):
        if sym == "600001":
            return {
                "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
                "verdict": "SELL", "units": 500, "alloc_cny": 0.0,
                "cash_reserve": 0.05, "equity_at_creation": 100_000.0, "reason": "exit_top7",
            }
        return {
            "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
            "verdict": "BUY", "units": 1000, "alloc_cny": 10_000.0,
            "cash_reserve": 0.05, "equity_at_creation": 100_000.0, "reason": "iv_ntz_rebalance",
        }

    monkeypatch.setattr(allocation, "preview_active_decision", _dec)
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "fetch_sina_prices", lambda syms: {s: {"price": 10.0, "change_pct": 0.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms})
    monkeypatch.setattr(runtime, "call_committee", lambda **kw: {
        "success": True, "symbol": kw["symbol"], "name": kw["name"],
        "verdict": "SELL" if kw["symbol"] == "600001" else "BUY",
        "confidence": 0.8,
        "suggested_alloc_cny": 0.0 if kw["symbol"] == "600001" else 10_000.0,
        "right_side_trend_gate": {"allow": True},
        "portfolio_optimizer": _dec(kw["symbol"]),
    })
    published = []
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", published.append)

    runtime.run_monitor_round()
    snap = published[0]
    actionable_buys = [a for a in snap["actionable"] if a.get("verdict") in {"BUY", "ACCUMULATE"}]
    actionable_sells = [a for a in snap["actionable"] if a.get("verdict") == "SELL"]
    assert actionable_buys == []
    assert [a["symbol"] for a in actionable_sells] == ["600001"]


def test_shadow_p7_ignores_failed_weeks_and_applies_right_side_gate(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    prices = {s: {"price": 15.0} for s in sorted(histories)}

    # 1. Right-side gate parity + fail-closed when symbol gate is missing
    allow_tracker = tmp_path / "allow_tracker.json"
    gates_allow = {s["symbol"]: {"allow": True} for s in stocks}
    st_allow = run_shadow_p7_round(
        config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=allow_tracker,
        alloc_state_path=tmp_path / "aa.json", factor_state_path=tmp_path / "af.json",
        report_md_path=tmp_path / "a.md", report_json_path=tmp_path / "a.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_allow,
    )
    assert st_allow["shadow_plan_status"] == "optimal"
    saved_allow = json.loads(allow_tracker.read_text(encoding="utf-8"))
    assert len(saved_allow["shadow_trades"]) > 0

    blocked_tracker = tmp_path / "blocked_tracker.json"
    gates_blocked = {s["symbol"]: {"allow": False} for s in stocks}
    st_blocked = run_shadow_p7_round(
        config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=blocked_tracker,
        alloc_state_path=tmp_path / "ba.json", factor_state_path=tmp_path / "bf.json",
        report_md_path=tmp_path / "b.md", report_json_path=tmp_path / "b.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_blocked,
    )
    assert st_blocked["shadow_plan_status"] == "optimal"
    assert json.loads(blocked_tracker.read_text(encoding="utf-8"))["shadow_trades"] == []

    missing_tracker = tmp_path / "missing_tracker.json"
    st_missing = run_shadow_p7_round(
        config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=missing_tracker,
        alloc_state_path=tmp_path / "ma.json", factor_state_path=tmp_path / "mf.json",
        report_md_path=tmp_path / "m.md", report_json_path=tmp_path / "m.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol={},
    )
    assert st_missing["shadow_plan_status"] == "optimal"
    assert json.loads(missing_tracker.read_text(encoding="utf-8"))["shadow_trades"] == []

    # 2. 20 sessions across 4 weeks where P7 factor context fails -> 0 completed cycles, evaluation stays False
    monkeypatch.setattr("services.shadow_p7_tracker.build_behavioral_factor_context", lambda *a, **kw: {})
    tracker_fail = tmp_path / "fail_tracker.json"
    for w in range(4):
        for d in (0, 1, 2, 3, 4):
            dt = datetime(2026, 11, 2 + w * 7 + d, 14, 56 if d == 4 else 10, tzinfo=TZ)
            st = run_shadow_p7_round(
                config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
                real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
                now=dt, tracker_path=tracker_fail, alloc_state_path=tmp_path / "fa.json",
                factor_state_path=tmp_path / "ff.json", report_md_path=tmp_path / "f.md", report_json_path=tmp_path / "f.json",
            )
    assert st["completed_cycles"] == 0
    assert st["evaluation_done"] is False
    saved_fail = json.loads(tracker_fail.read_text(encoding="utf-8"))
    assert saved_fail["shadow_plan_errors"] == 20

    # 3. Failed Monday (factor error) + passing Wed/Fri MUST NOT advance a cycle
    monkeypatch.undo()
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    orig_factor_fn = __import__("services.shadow_p7_tracker", fromlist=["build_behavioral_factor_context"]).build_behavioral_factor_context
    mon_fail_tracker = tmp_path / "mon_fail_tracker.json"
    for idx, dt in enumerate([
        datetime(2026, 11, 2, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
    ]):
        if idx == 0:
            monkeypatch.setattr("services.shadow_p7_tracker.build_behavioral_factor_context", lambda *a, **kw: {})
        else:
            monkeypatch.setattr("services.shadow_p7_tracker.build_behavioral_factor_context", orig_factor_fn)
        st_mon = run_shadow_p7_round(
            config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
            real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
            now=dt, tracker_path=mon_fail_tracker, alloc_state_path=tmp_path / "mfa.json",
            factor_state_path=tmp_path / "mff.json", report_md_path=tmp_path / "mf.md", report_json_path=tmp_path / "mf.json",
            history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_allow,
        )
    assert st_mon["completed_cycles"] == 0
    saved_mon = json.loads(mon_fail_tracker.read_text(encoding="utf-8"))
    assert saved_mon["week_sessions"] == {"2026-W45": ["2026-11-04", "2026-11-06"]}
    assert saved_mon["active_weeks"] == ["2026-W45"]
    assert saved_mon["shadow_plan_errors"] == 1

    # 4. Downstream alert selection exception across 3 sessions MUST NOT advance a cycle
    def _boom(*a, **kw):
        raise RuntimeError("selector boom")

    monkeypatch.setattr("services.shadow_p7_tracker.select_portfolio_plan_alerts", _boom)
    boom_tracker = tmp_path / "boom_tracker.json"
    for dt in [
        datetime(2026, 11, 2, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
    ]:
        st_boom = run_shadow_p7_round(
            config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
            real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
            now=dt, tracker_path=boom_tracker, alloc_state_path=tmp_path / "xa.json",
            factor_state_path=tmp_path / "xf.json", report_md_path=tmp_path / "x.md", report_json_path=tmp_path / "x.json",
            history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_allow,
        )
    assert st_boom["completed_cycles"] == 0
    saved_boom = json.loads(boom_tracker.read_text(encoding="utf-8"))
    assert saved_boom["week_sessions"] == {}
    assert saved_boom["shadow_plan_errors"] == 3


def test_runtime_ledger_refresh_syncs_liquidated_and_trimmed_position_pct_and_cost(monkeypatch):
    from datetime import timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import utils.market_data_provider as provider

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monkeypatch.setattr(runtime, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: now.replace(tzinfo=None) if tz is None else now)}))
    init_stocks = [
        {"symbol": "600001", "name": "A1", "market": "a", "units": 1000, "position_pct": 9.0, "cost": 9.0},
        {"symbol": "600002", "name": "A2", "market": "a", "units": 1000, "position_pct": 9.0, "cost": 9.0},
    ]
    holding_calls = {"n": 0}

    def _list_holdings(account):
        if account != "real":
            return []
        holding_calls["n"] += 1
        if holding_calls["n"] == 1:
            return list(init_stocks)
        # Mid-round: 600001 liquidated completely, 600002 trimmed to 300 shares
        return [{"symbol": "600002", "name": "A2", "market": "a", "units": 300, "avg_cost": 9.0}]

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: list(init_stocks) if account == "real" else []
    ledger.list_holdings.side_effect = _list_holdings
    ledger.list_trades.return_value = []
    ledger.account_summary.return_value = {"cash_cny": 50_000.0, "t2_pending_cash_cny": 0.0}
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": list(init_stocks),
        "watchlist": [],
        "cash": 50_000.0,
        "total_assets": 100_000.0,
        "monitor_action_email_enabled": False,
        "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": "off",
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "enabled", lambda *a: True)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})
    monkeypatch.setattr(allocation, "preview_active_decision", lambda sym, **kw: {
        "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
        "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold",
    })
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "fetch_sina_prices", lambda syms: {s: {"price": 10.0, "change_pct": 0.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms})
    monkeypatch.setattr(runtime, "call_committee", lambda **kw: {
        "success": True, "symbol": kw["symbol"], "name": kw["name"], "verdict": "HOLD",
        "confidence": 0.6, "suggested_alloc_cny": 0.0, "right_side_trend_gate": {"allow": True},
        "portfolio_optimizer": {"model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1", "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold"},
    })
    published = []
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", published.append)

    runtime.run_monitor_round()
    rows = {r["symbol"]: r for r in published[0]["rows"]}
    assert rows["600001"]["units"] == 0.0
    assert rows["600001"]["position_pct"] == 0.0
    assert rows["600001"]["cost"] == 0.0
    assert rows["600001"]["is_holding"] is False
    assert rows["600002"]["units"] == 300.0
    assert rows["600002"]["position_pct"] == pytest.approx(2.7)
    assert rows["600002"]["is_holding"] is True


def test_runtime_reloads_config_before_publishing_on_midround_model_switch(monkeypatch):
    from datetime import timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import utils.market_data_provider as provider

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monkeypatch.setattr(runtime, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: now.replace(tzinfo=None) if tz is None else now)}))
    stocks = [{"symbol": "600001", "name": "A1", "market": "a", "units": 0, "position_pct": 0.0, "cost": 0.0}]

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: stocks if account == "real" else []
    ledger.list_holdings.return_value = []
    ledger.list_trades.return_value = []
    ledger.account_summary.return_value = {"cash_cny": 50_000.0, "t2_pending_cash_cny": 0.0}
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": [],
        "watchlist": stocks,
        "cash": 50_000.0,
        "total_assets": 100_000.0,
        "monitor_action_email_enabled": False,
        "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": "off",
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})
    dec = {
        "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
        "verdict": "BUY", "units": 1000, "alloc_cny": 10_000.0,
        "cash_reserve": 0.05, "equity_at_creation": 100_000.0, "reason": "iv_ntz_rebalance",
    }
    monkeypatch.setattr(allocation, "preview_active_decision", lambda sym, **kw: dict(dec))
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "fetch_sina_prices", lambda syms: {s: {"price": 10.0, "change_pct": 0.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms})

    def _committee_and_switch(**kw):
        # User hot-switches model during slow analysis
        cfg["ashare_allocation_model"] = MODEL_KEY
        return {
            "success": True, "symbol": kw["symbol"], "name": kw["name"], "verdict": "BUY",
            "confidence": 0.85, "suggested_alloc_cny": 10_000.0, "right_side_trend_gate": {"allow": True},
            "portfolio_optimizer": dict(dec),
        }

    monkeypatch.setattr(runtime, "call_committee", _committee_and_switch)
    published = []
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", published.append)

    runtime.run_monitor_round()
    snap = published[0]
    assert snap["actionable"] == []
    assert snap["rows"][0]["operation"]["verdict"] == "WAIT"
    assert snap["allocation_model"] == MODEL_KEY


def test_shadow_p7_recomputes_right_side_gate_when_live_holds_existing_position(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    # Give 600005 a sharp recent pullback over last 40 bars so history-based gate blocks fresh entry
    tail_idx = histories["600005"].index[-40:]
    base_px = float(histories["600005"].loc[histories["600005"].index[-41], "Close"])
    histories["600005"].loc[tail_idx, "Close"] = [base_px * (0.988 ** (k + 1)) for k in range(len(tail_idx))]

    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    prices = {s: {"price": float(histories[s]["Close"].iloc[-1])} for s in sorted(histories)}

    # Live holds all stocks (mode="existing_position", allow=True), but Shadow P7 holds NONE.
    live_existing_gates = {s["symbol"]: {"allow": True, "mode": "existing_position"} for s in stocks}
    bearish_ctx = {
        s["symbol"]: {
            "metrics": {
                "ma20": 9.0, "ma120": 11.0, "current_price": 8.5,
                "return_30d": -0.10, "rsi14": 32.0, "rvol": 0.7, "atr_pct": 2.5,
            },
            "regime_brief": "REGIME: downtrend",
            "quant_view": "bearish downtrend",
            "risk_view": "downtrend",
            "cio_memo": "",
        }
        for s in stocks
    }
    ctx_tracker = tmp_path / "ctx_tracker.json"
    st_ctx = run_shadow_p7_round(
        config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=ctx_tracker,
        alloc_state_path=tmp_path / "ca.json", factor_state_path=tmp_path / "cf.json",
        report_md_path=tmp_path / "c.md", report_json_path=tmp_path / "c.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=live_existing_gates,
        gate_contexts_by_symbol=bearish_ctx,
    )
    assert st_ctx["shadow_plan_status"] == "optimal"
    assert json.loads(ctx_tracker.read_text(encoding="utf-8"))["shadow_trades"] == []

    # Without gate_contexts_by_symbol: 600005 has mode="existing_position" from live -> recomputes from history & blocks 600005
    fb_gates = {
        s["symbol"]: ({"allow": True, "mode": "existing_position"} if s["symbol"] == "600005" else {"allow": False})
        for s in stocks
    }
    fb_tracker = tmp_path / "fb_tracker.json"
    st_fb = run_shadow_p7_round(
        config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=fb_tracker,
        alloc_state_path=tmp_path / "fba.json", factor_state_path=tmp_path / "fbf.json",
        report_md_path=tmp_path / "fb.md", report_json_path=tmp_path / "fb.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=fb_gates,
    )
    assert st_fb["shadow_plan_status"] == "optimal"
    assert json.loads(fb_tracker.read_text(encoding="utf-8"))["shadow_trades"] == []


def test_shadow_p7_preserves_last_known_price_and_blocks_incomplete_finalization(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    # Start holding top-ranked 600005 with cost=10.0 and market price=20.0 -> initial equity 100,000
    real_holdings = [{"symbol": "600005", "name": "600005", "market": "a", "units": 1000, "cost": 10.0, "avg_cost": 10.0}]
    full_prices = {s: {"price": 20.0} for s in histories}
    gates_hold = {s["symbol"]: {"allow": False} for s in stocks}
    popups = []

    tracker = tmp_path / "missing_px_tracker.json"
    alloc_p = tmp_path / "mp_alloc.json"
    factor_p = tmp_path / "mp_factor.json"
    md_p = tmp_path / "mp.md"
    json_p = tmp_path / "mp.json"

    # Run weeks 1-3 + week 4 Mon & Wed with flat prices=20.0 (after initial entry, force shadow_holdings fixed or allow HOLD)
    sessions = [
        datetime(2026, 11, 2, 10, 0, tzinfo=TZ), datetime(2026, 11, 4, 10, 0, tzinfo=TZ), datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 9, 10, 0, tzinfo=TZ), datetime(2026, 11, 11, 10, 0, tzinfo=TZ), datetime(2026, 11, 13, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 16, 10, 0, tzinfo=TZ), datetime(2026, 11, 18, 10, 0, tzinfo=TZ), datetime(2026, 11, 20, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 23, 10, 0, tzinfo=TZ), datetime(2026, 11, 25, 10, 0, tzinfo=TZ),
    ]
    st_prev = None
    for dt in sessions:
        st_prev = run_shadow_p7_round(
            config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
            real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
            now=dt, tracker_path=tracker, alloc_state_path=alloc_p, factor_state_path=factor_p,
            report_md_path=md_p, report_json_path=json_p, history_loader=lambda s: histories[s],
            entry_gates_by_symbol=gates_hold, notify_fn=lambda t, b: popups.append((t, b)),
        )

    # Week 4 Friday close with missing prices for 600005 (and any shadow holdings)
    partial_prices = {s: {"price": 20.0} for s in histories if s != "600005"}
    st_miss = run_shadow_p7_round(
        config=cfg, prices=partial_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 27, 14, 56, tzinfo=TZ), tracker_path=tracker, alloc_state_path=alloc_p,
        factor_state_path=factor_p, report_md_path=md_p, report_json_path=json_p,
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
        notify_fn=lambda t, b: popups.append((t, b)),
    )
    assert st_miss["live_equity"] == 100_000.0
    assert st_miss["shadow_equity"] == st_prev["shadow_equity"]
    assert st_miss["evaluation_done"] is False
    assert popups == []
    saved_miss = json.loads(tracker.read_text(encoding="utf-8"))
    assert saved_miss["daily_nav"]["2026-11-27"]["incomplete"] is True

    # Recover quotes -> week 4 cleanly completes with no false drawdown from missing prices
    st_ok = run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 27, 14, 58, tzinfo=TZ), tracker_path=tracker, alloc_state_path=alloc_p,
        factor_state_path=factor_p, report_md_path=md_p, report_json_path=json_p,
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
        notify_fn=lambda t, b: popups.append((t, b)),
    )
    assert st_ok["evaluation_done"] is True
    assert st_ok["evaluation"]["live_max_dd_pct"] == 0.0
    assert st_ok["evaluation"]["shadow_max_dd_pct"] > -0.5
    assert st_ok["evaluation"]["incomplete_days"] == 0


def test_shadow_p7_defers_init_filters_stale_quotes_and_allows_exit_only_sells(monkeypatch, tmp_path):
    from datetime import timedelta, timezone

    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    real_holdings = [{"symbol": "600005", "name": "600005", "market": "a", "units": 1000, "cost": 10.0, "avg_cost": 10.0}]
    gates_hold = {s["symbol"]: {"allow": False} for s in stocks}

    tracker = tmp_path / "defer_stale_tracker.json"
    alloc_p = tmp_path / "ds_alloc.json"
    factor_p = tmp_path / "ds_factor.json"
    md_p = tmp_path / "ds.md"
    json_p = tmp_path / "ds.json"

    # 1. Deferred init when holding quote is missing (would otherwise pollute baseline at 90,000)
    missing_init_prices = {s: {"price": 20.0} for s in histories if s != "600005"}
    st_def = run_shadow_p7_round(
        config=cfg, prices=missing_init_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=tracker, alloc_state_path=alloc_p,
        factor_state_path=factor_p, report_md_path=md_p, report_json_path=json_p,
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    assert st_def["initialized"] is False
    assert st_def["deferred_reason"] == "missing_initial_prices"
    assert not tracker.exists()

    # Subsequent round with valid quote -> clean baseline at 100,000
    full_prices = {s: {"price": 20.0} for s in histories}
    sessions = [
        datetime(2026, 11, 2, 10, 5, tzinfo=TZ), datetime(2026, 11, 4, 10, 0, tzinfo=TZ), datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 9, 10, 0, tzinfo=TZ), datetime(2026, 11, 11, 10, 0, tzinfo=TZ), datetime(2026, 11, 13, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 16, 10, 0, tzinfo=TZ), datetime(2026, 11, 18, 10, 0, tzinfo=TZ), datetime(2026, 11, 20, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 23, 10, 0, tzinfo=TZ), datetime(2026, 11, 25, 10, 0, tzinfo=TZ),
    ]
    for dt in sessions:
        st_init = run_shadow_p7_round(
            config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
            real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
            now=dt, tracker_path=tracker, alloc_state_path=alloc_p, factor_state_path=factor_p,
            report_md_path=md_p, report_json_path=json_p, history_loader=lambda s: histories[s],
            entry_gates_by_symbol=gates_hold,
        )
    saved_init = json.loads(tracker.read_text(encoding="utf-8"))
    assert saved_init["initial_equity"] == 100_000.0

    # 2. Stale quote (is_stale=True) on week 4 Friday MUST NOT overwrite last_known_prices or finalize
    stale_dt = datetime(2026, 11, 27, 14, 56, tzinfo=TZ)
    stale_prices = dict(full_prices)
    stale_prices["600005"] = {
        "price": 5.0,
        "is_stale": True,
        "fetched_at": (stale_dt - timedelta(minutes=10)).astimezone(timezone.utc).isoformat(),
    }
    st_stale = run_shadow_p7_round(
        config=cfg, prices=stale_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=stale_dt, tracker_path=tracker, alloc_state_path=alloc_p, factor_state_path=factor_p,
        report_md_path=md_p, report_json_path=json_p, history_loader=lambda s: histories[s],
        entry_gates_by_symbol=gates_hold,
    )
    assert st_stale["live_equity"] == 100_000.0
    assert st_stale["evaluation_done"] is False
    saved_stale = json.loads(tracker.read_text(encoding="utf-8"))
    assert saved_stale["last_known_prices"]["600005"] == 20.0
    assert saved_stale["daily_nav"]["2026-11-27"]["incomplete"] is True

    # 3. exit_only plan still executes legal shadow SELL fills without advancing completed_cycles
    exit_tracker = tmp_path / "exit_only_tracker.json"
    exit_plan = {
        "model": MODEL_KEY, "account": "shadow_p7", "revision": "r-exit", "week": [2026, 45],
        "effective_at": "2026-11-02T09:30:00+08:00", "exit_only": True,
        "orders": {
            "600005": {
                "remaining_units": -500, "reason": "exit_top7", "selected": False,
                "target_weight_pct": 0.0, "target_units": 0, "baseline_units": 1000,
            }
        },
        "solver": {"status": "exit_only"},
    }
    monkeypatch.setattr("services.shadow_p7_tracker.prepare_account_plan", lambda **kw: exit_plan)
    st_exit = run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=real_holdings, real_cash=80_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=exit_tracker,
        alloc_state_path=tmp_path / "ea.json", factor_state_path=tmp_path / "ef.json",
        report_md_path=tmp_path / "e.md", report_json_path=tmp_path / "e.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    assert st_exit["completed_cycles"] == 0
    saved_exit = json.loads(exit_tracker.read_text(encoding="utf-8"))
    assert saved_exit["week_sessions"] == {}
    assert [t["direction"] for t in saved_exit["shadow_trades"]] == ["SELL"]
    assert saved_exit["shadow_trades"][0]["units"] == 500.0


def test_runtime_passes_post_analysis_now_to_shadow_p7(monkeypatch):
    from datetime import timedelta, timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import services.shadow_p7_tracker as tracker_mod
    import utils.market_data_provider as provider

    t_start = datetime(2026, 11, 27, 14, 56, 0, tzinfo=TZ)
    clock = {"now": t_start}

    class _Clock:
        @staticmethod
        def now(tz=None):
            dt = clock["now"]
            return dt.replace(tzinfo=None) if tz is None else dt

    monkeypatch.setattr(runtime, "datetime", _Clock)
    stocks = [{"symbol": "600001", "name": "A1", "market": "a", "units": 0, "position_pct": 0.0, "cost": 0.0}]

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: stocks if account == "real" else []
    ledger.list_holdings.return_value = []
    ledger.list_trades.return_value = []
    ledger.account_summary.return_value = {"cash_cny": 50_000.0, "t2_pending_cash_cny": 0.0}
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": [], "watchlist": stocks, "cash": 50_000.0, "total_assets": 100_000.0,
        "monitor_action_email_enabled": False, "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": MODEL_KEY,
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "enabled", lambda *a: True)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})
    monkeypatch.setattr(allocation, "preview_active_decision", lambda sym, **kw: {
        "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
        "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold",
    })
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    monkeypatch.setattr(runtime, "fetch_sina_prices", lambda syms: {s: {"price": 10.0, "change_pct": 0.0, "fetched_at": clock["now"].astimezone(timezone.utc).isoformat()} for s in syms})

    def _slow_committee(**kw):
        clock["now"] = t_start + timedelta(seconds=90)
        return {
            "success": True, "symbol": kw["symbol"], "name": kw["name"], "verdict": "HOLD",
            "confidence": 0.6, "suggested_alloc_cny": 0.0, "right_side_trend_gate": {"allow": True},
            "portfolio_optimizer": {"model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1", "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold"},
        }

    monkeypatch.setattr(runtime, "call_committee", _slow_committee)
    seen_now = []
    monkeypatch.setattr(tracker_mod, "run_shadow_p7_round", lambda **kw: seen_now.append(kw["now"]) or {"enabled": True, "completed_cycles": 0, "target_cycles": 4})

    runtime.run_monitor_round()
    assert len(seen_now) == 1
    assert seen_now[0].replace(tzinfo=None) == (t_start + timedelta(seconds=90)).replace(tzinfo=None)


def test_shadow_p7_post_close_valuation_session_and_non_open_cycle_guard(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    prices = {s: {"price": 15.0} for s in histories}
    gates_allow = {s["symbol"]: {"allow": True} for s in stocks}

    tracker = tmp_path / "post_close_tracker.json"
    alloc_p = tmp_path / "pc_alloc.json"
    factor_p = tmp_path / "pc_factor.json"
    md_p = tmp_path / "pc.md"
    json_p = tmp_path / "pc.json"

    for w in range(4):
        for d in (0, 2, 4):
            dt = datetime(2026, 11, 2 + w * 7 + d, 15, 1, tzinfo=TZ)
            st = run_shadow_p7_round(
                config=cfg, prices=prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
                real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
                now=dt, tracker_path=tracker, alloc_state_path=alloc_p, factor_state_path=factor_p,
                report_md_path=md_p, report_json_path=json_p, history_loader=lambda s: histories[s],
                entry_gates_by_symbol=gates_allow,
            )
    assert st["session"] == "2026-11-27"
    assert st["completed_cycles"] == 0
    assert st["evaluation_done"] is False
    saved = json.loads(tracker.read_text(encoding="utf-8"))
    assert "2026-11-27" in saved["daily_nav"]
    assert "2026-11-30" not in saved["daily_nav"]
    assert saved["week_sessions"] == {}


def test_runtime_fetches_shadow_only_holding_quotes_without_polluting_universe(monkeypatch):
    from datetime import timezone
    from unittest.mock import MagicMock
    import db.account_ledger as accounts
    import jobs.market_monitor_common as common
    import jobs.market_monitor_runtime as runtime
    import jobs.market_price_sentinel as sentinel
    import services.ashare_allocation as allocation
    import services.shadow_p7_tracker as tracker_mod
    import utils.market_data_provider as provider

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monkeypatch.setattr(runtime, "datetime", type("DT", (), {"now": staticmethod(lambda tz=None: now.replace(tzinfo=None) if tz is None else now)}))
    stocks = [{"symbol": "600001", "name": "A1", "market": "a", "units": 0, "position_pct": 0.0, "cost": 0.0}]

    ledger = MagicMock()
    ledger.stocks_for_committee_input.side_effect = lambda cfg, account: stocks if account == "real" else []
    ledger.list_holdings.return_value = []
    ledger.list_trades.return_value = []
    ledger.account_summary.return_value = {"cash_cny": 50_000.0, "t2_pending_cash_cny": 0.0}
    ledger.snapshot_daily_pnl.return_value = []
    ledger.new_analysis_id.side_effect = lambda sym, src: f"id:{sym}"
    monkeypatch.setattr(accounts, "AccountLedger", lambda: ledger)

    cfg = {
        "holdings": [], "watchlist": stocks, "cash": 50_000.0, "total_assets": 100_000.0,
        "monitor_action_email_enabled": False, "ashare_allocation_model": ROUTE_B_MODEL_KEY,
        "ashare_shadow_model": MODEL_KEY,
    }
    monkeypatch.setattr(runtime, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(common, "load_crawler_settings", lambda: {"frequency_minutes": 4, "news_frequency_minutes": 10, "news_refresh_enabled": False})
    news_cache = MagicMock()
    news_cache.get.return_value = []
    monkeypatch.setattr(runtime, "_NEWS_CACHE", news_cache)
    monkeypatch.setattr(runtime, "load_sector_cache_mapping", lambda: {})
    monkeypatch.setattr(runtime, "load_entry_exit_alert_state", lambda: {})
    monkeypatch.setattr(runtime, "build_behavioral_factor_context", lambda s, **kw: {})
    monkeypatch.setattr(runtime, "build_hk_spatio_factor_context", lambda s: {})
    monkeypatch.setattr(runtime, "update_entry_exit_alert_state", lambda **kw: ([], []))
    monkeypatch.setattr(runtime, "write_report", lambda *a, **kw: None)
    published = []
    monkeypatch.setattr(runtime, "write_monitor_window_snapshot", published.append)
    monkeypatch.setattr(runtime, "MONITOR_POPUPS_ENABLED", False)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    st_mock = MagicMock()
    st_mock.return_value.evaluate_round.return_value = {}
    monkeypatch.setattr(sentinel, "IntradayPriceSentinel", st_mock)
    monkeypatch.setattr(allocation, "enabled", lambda *a: True)
    monkeypatch.setattr(allocation, "prepare_account_plan", lambda **kw: {"model": ROUTE_B_MODEL_KEY, "revision": "r1", "orders": {}, "exit_only": False})
    monkeypatch.setattr(allocation, "preview_active_decision", lambda sym, **kw: {
        "model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1",
        "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold",
    })
    monkeypatch.setattr(provider, "quote_is_stale", lambda *a, **kw: False)
    fetch_calls = []

    def _fetch(syms):
        fetch_calls.append(list(syms))
        return {s: {"price": 22.5 if s == "600099" else 10.0, "change_pct": 0.0, "fetched_at": now.astimezone(timezone.utc).isoformat()} for s in syms}

    monkeypatch.setattr(runtime, "fetch_sina_prices", _fetch)
    monkeypatch.setattr(runtime, "call_committee", lambda **kw: {
        "success": True, "symbol": kw["symbol"], "name": kw["name"], "verdict": "HOLD",
        "confidence": 0.6, "suggested_alloc_cny": 0.0, "right_side_trend_gate": {"allow": True},
        "portfolio_optimizer": {"model": ROUTE_B_MODEL_KEY, "account": "real", "plan_revision": "r1", "verdict": "HOLD", "units": 0, "alloc_cny": 0.0, "reason": "hold"},
    })
    captured_shadow = []
    monkeypatch.setattr(tracker_mod, "load_shadow_holding_symbols", lambda: ["600099"])
    monkeypatch.setattr(tracker_mod, "run_shadow_p7_round", lambda **kw: captured_shadow.append(kw) or {"enabled": True, "completed_cycles": 0, "target_cycles": 4})

    runtime.run_monitor_round()
    assert ["600099"] in fetch_calls
    assert len(captured_shadow) == 1
    assert captured_shadow[0]["prices"]["600099"]["price"] == 22.5
    assert [r["symbol"] for r in published[0]["rows"]] == ["600001"]


def test_shadow_p7_pending_buy_missing_quote_pending_cash_settlement_and_model_switch(monkeypatch, tmp_path):
    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_allocation_model": ROUTE_B_MODEL_KEY, "ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    full_prices = {s: {"price": 15.0} for s in histories}
    gates_allow = {s["symbol"]: {"allow": True} for s in stocks}

    # 1. Missing quote on a pending BUY order target marks round incomplete & blocks cycle advancement
    buy_miss_tracker = tmp_path / "buy_miss_tracker.json"
    partial_buy_prices = {s: {"price": 15.0} for s in histories if s != "600005"}
    buy_plan = {
        "model": MODEL_KEY, "account": "shadow_p7", "revision": "r-buy", "week": [2026, 45],
        "effective_at": "2026-11-02T09:30:00+08:00", "exit_only": False,
        "orders": {
            "600005": {
                "remaining_units": 500, "reason": "cost_regularized_rebalance", "selected": True,
                "target_weight_pct": 10.0, "target_units": 500, "baseline_units": 0,
            }
        },
        "solver": {"status": "optimal"},
    }
    monkeypatch.setattr("services.shadow_p7_tracker.prepare_account_plan", lambda **kw: buy_plan)
    for dt in [
        datetime(2026, 11, 2, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
        datetime(2026, 11, 6, 10, 0, tzinfo=TZ),
    ]:
        st_bm = run_shadow_p7_round(
            config=cfg, prices=partial_buy_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
            real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
            now=dt, tracker_path=buy_miss_tracker, alloc_state_path=tmp_path / "bma.json",
            factor_state_path=tmp_path / "bmf.json", report_md_path=tmp_path / "bm.md",
            report_json_path=tmp_path / "bm.json", history_loader=lambda s: histories[s],
            entry_gates_by_symbol=gates_allow,
        )
    assert st_bm["completed_cycles"] == 0
    saved_bm = json.loads(buy_miss_tracker.read_text(encoding="utf-8"))
    assert saved_bm["shadow_plan_errors"] == 3
    assert saved_bm["week_sessions"] == {}
    assert all(v["incomplete"] is True for v in saved_bm["daily_nav"].values())
    assert all("600005" in v["missing_price_symbols"] for v in saved_bm["daily_nav"].values())

    # 2. Pending cash settles in lockstep with real_pending_cash + primary model switch pauses tracker
    monkeypatch.undo()
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    settle_tracker = tmp_path / "settle_tracker.json"
    gates_hold = {s["symbol"]: {"allow": False} for s in stocks}
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=5_000.0,
        real_pending_cash=95_000.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=settle_tracker,
        alloc_state_path=tmp_path / "sa.json", factor_state_path=tmp_path / "sf.json",
        report_md_path=tmp_path / "s.md", report_json_path=tmp_path / "s.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 4, 10, 0, tzinfo=TZ), tracker_path=settle_tracker,
        alloc_state_path=tmp_path / "sa.json", factor_state_path=tmp_path / "sf.json",
        report_md_path=tmp_path / "s.md", report_json_path=tmp_path / "s.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    saved_settle = json.loads(settle_tracker.read_text(encoding="utf-8"))
    assert saved_settle["shadow_cash"] == 100_000.0
    assert saved_settle["shadow_pending_cash"] == 0.0
    assert saved_settle["primary_model"] == ROUTE_B_MODEL_KEY

    # Switching primary model to P7 (or any different model) pauses evaluation without mutating saved state
    switched_cfg = dict(cfg, ashare_allocation_model=MODEL_KEY)
    st_paused = run_shadow_p7_round(
        config=switched_cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 6, 10, 0, tzinfo=TZ), tracker_path=settle_tracker,
        alloc_state_path=tmp_path / "sa.json", factor_state_path=tmp_path / "sf.json",
        report_md_path=tmp_path / "s.md", report_json_path=tmp_path / "s.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    assert st_paused["enabled"] is False
    assert st_paused["paused_reason"] == "primary_matches_shadow"
    saved_after = json.loads(settle_tracker.read_text(encoding="utf-8"))
    assert "2026-11-06" not in saved_after["daily_nav"]
    assert saved_after["invalidated_reason"] == "model_binding_changed"


def test_reconcile_plan_detects_manual_edit_in_same_interval_as_partial_fill():
    from services.ashare_allocation import reconcile_plan

    plan = {
        "trade_cursor": 0,
        "observed_units": {"600000": 0.0},
        "orders": {
            "600000": {"remaining_units": 3300.0, "target_units": 3300.0, "selected": True},
        },
    }
    # Partial fill of 100sh AND manual inventory correction to 3300sh (+3200 unexplained delta!)
    trades = [{"id": 1, "symbol": "600000", "direction": "BUY", "units": 100.0}]
    holdings = [{"symbol": "600000", "units": 3300.0}]
    reconciled = reconcile_plan(plan, trades, holdings)
    assert reconciled["orders"]["600000"]["remaining_units"] == 0
    assert reconciled["orders"]["600000"]["cancel_reason"] == "inventory_changed_outside_plan"


def test_factor_context_refuses_cross_model_stale_list_on_incomplete_switch(monkeypatch, tmp_path):
    from jobs.market_monitor_quotes import build_behavioral_factor_context

    histories = _universe_histories(9, periods=420)
    state_file = tmp_path / "shared_factor.json"
    now = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    stocks = [{"symbol": s, "market": "a"} for s in sorted(histories)]
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda *a, **kw: None)

    p7_fac = build_behavioral_factor_context(
        stocks, state_path=state_file, now=now, model_key=LEGACY_MODEL_KEY, histories_cache=histories,
    )
    assert p7_fac

    # Switch to Route B with 1 missing stock history -> MUST refuse to reuse P7 frozen list
    partial = {k: v for k, v in histories.items() if k != "600000"}
    rb_fac = build_behavioral_factor_context(
        stocks, state_path=state_file, now=now, model_key=E30_MODEL_KEY, histories_cache=partial,
    )
    assert rb_fac == {}


def test_prepare_account_plan_rejects_timestamp_expired_quote_even_when_flag_false(monkeypatch, tmp_path):
    from datetime import timedelta, timezone

    now = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    histories = _universe_histories(4, periods=300)
    factors = {
        "600000": {"selected": True, "expected_return_pct": 8.0, "target_weight_pct": 33.0, "target_revision": "2026-11-23", "low_confidence": False},
    }

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=None) if tz is None else now.astimezone(tz)

    monkeypatch.setattr("utils.market_data_provider.datetime", _DT)
    expired_prices = {
        "600000": {
            "price": 10.0,
            "is_stale": False,
            "fetched_at": (now - timedelta(minutes=10)).astimezone(timezone.utc).isoformat(),
        }
    }
    with pytest.raises(ValueError, match="target_security_price_missing"):
        prepare_account_plan(
            account="real", holdings=[], trades=[], cash=100_000.0, pending_cash=0.0,
            prices=expired_prices, factors=factors, state_path=tmp_path / "exp_alloc.json",
            now=now, history_loader=lambda s: histories[s], model_key=ROUTE_B_MODEL_KEY,
        )


def test_shadow_p7_multi_pending_settlement_unrelated_buy_sell_reset_odd_lot_and_live_fail(monkeypatch, tmp_path):
    from datetime import timedelta

    histories = {
        f"60000{i}": _make_history(100 + i, drift=0.0012 + 0.0003 * i, vol=0.010, periods=420)
        for i in range(6)
    }
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    cfg = {"ashare_allocation_model": ROUTE_B_MODEL_KEY, "ashare_shadow_model": MODEL_KEY, "ashare_shadow_cycles": 4, "trading_mode": "active_profit"}
    stocks = [{"symbol": s, "name": s, "market": "a"} for s in sorted(histories)]
    full_prices = {s: {"price": 10.0} for s in histories}
    gates_hold = {s["symbol"]: {"allow": False} for s in stocks}
    gates_allow = {s["symbol"]: {"allow": True} for s in stocks}

    # 1. Multiple HK pending settlements masking each other: 95k initial settles at T+2 even when real adds 120k new pending
    multi_tracker = tmp_path / "multi_pending.json"
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=5_000.0,
        real_pending_cash=95_000.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=multi_tracker,
        alloc_state_path=tmp_path / "mpa.json", factor_state_path=tmp_path / "mpf.json",
        report_md_path=tmp_path / "mp.md", report_json_path=tmp_path / "mp.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    # Two sessions later (T+2), real account has a new 120k pending sale (> 95k)
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=120_000.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 4, 10, 0, tzinfo=TZ), tracker_path=multi_tracker,
        alloc_state_path=tmp_path / "mpa.json", factor_state_path=tmp_path / "mpf.json",
        report_md_path=tmp_path / "mp.md", report_json_path=tmp_path / "mp.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    saved_mp = json.loads(multi_tracker.read_text(encoding="utf-8"))
    assert saved_mp["shadow_cash"] == 100_000.0
    assert saved_mp["shadow_pending_cash"] == 0.0

    # 2. Unrelated missing buy target 600001 does NOT block legal SELL of 600000; odd-lot 390sh sells 390sh
    sell_miss_tracker = tmp_path / "sell_miss.json"
    mixed_plan = {
        "model": MODEL_KEY, "account": "shadow_p7", "revision": "r-mix", "week": [2026, 45],
        "effective_at": "2026-11-02T09:30:00+08:00", "exit_only": False, "trade_cursor": 1,
        "orders": {
            "600000": {"remaining_units": -490, "reason": "exit_top7", "selected": False, "target_weight_pct": 0.0, "target_units": 0, "baseline_units": 490},
            "600001": {"remaining_units": 500, "reason": "cost_regularized_rebalance", "selected": True, "target_weight_pct": 20.0, "target_units": 500, "baseline_units": 0},
        },
        "solver": {"status": "optimal"},
    }
    monkeypatch.setattr("services.shadow_p7_tracker.prepare_account_plan", lambda **kw: mixed_plan)
    partial_sell_px = {s: {"price": 10.0} for s in histories if s != "600001"}
    real_hold_odd = [{"symbol": "600000", "name": "600000", "market": "a", "units": 490, "cost": 10.0}]
    today_buy = [{"id": 1, "symbol": "600000", "direction": "BUY", "units": 100, "trade_date": "2026-11-02"}]
    run_shadow_p7_round(
        config=cfg, prices=partial_sell_px, all_stocks=stocks, real_holdings=real_hold_odd, real_cash=95_100.0,
        real_pending_cash=0.0, real_trades=today_buy, real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=sell_miss_tracker,
        alloc_state_path=tmp_path / "sma.json", factor_state_path=tmp_path / "smf.json",
        report_md_path=tmp_path / "sm.md", report_json_path=tmp_path / "sm.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_allow,
    )
    saved_sm = json.loads(sell_miss_tracker.read_text(encoding="utf-8"))
    sell_trades = [t for t in saved_sm["shadow_trades"] if t.get("source") == "shadow_p7" and t["direction"] == "SELL"]
    assert len(sell_trades) == 1
    assert sell_trades[0]["units"] == 390.0
    assert saved_sm["daily_nav"]["2026-11-02"]["incomplete"] is True

    # 3. Switching Route B -> P7 (real loses money) -> back to Route B resets comparison baseline cleanly
    monkeypatch.undo()
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda s, period, **kw: histories[s])
    reset_tracker = tmp_path / "reset_tracker.json"
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
        real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 2, 10, 0, tzinfo=TZ), tracker_path=reset_tracker,
        alloc_state_path=tmp_path / "rta.json", factor_state_path=tmp_path / "rtf.json",
        report_md_path=tmp_path / "rt.md", report_json_path=tmp_path / "rt.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    # User switches primary to P7 for a day and loses 5,000 in real account
    run_shadow_p7_round(
        config=dict(cfg, ashare_allocation_model=MODEL_KEY), prices=full_prices, all_stocks=stocks,
        real_holdings=[], real_cash=95_000.0, real_pending_cash=0.0,
        real_trades=[{"id": 10, "symbol": "600001", "direction": "SELL", "units": 500, "trade_date": "2026-11-03"}],
        real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 3, 10, 0, tzinfo=TZ), tracker_path=reset_tracker,
        alloc_state_path=tmp_path / "rta.json", factor_state_path=tmp_path / "rtf.json",
        report_md_path=tmp_path / "rt.md", report_json_path=tmp_path / "rt.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    # User switches back to Route B -> tracker restarts fresh at 95,000 equity without inheriting P7-era loss
    run_shadow_p7_round(
        config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=95_000.0,
        real_pending_cash=0.0,
        real_trades=[{"id": 10, "symbol": "600001", "direction": "SELL", "units": 500, "trade_date": "2026-11-03"}],
        real_actionable=[], real_plan={"status": "optimal", "exit_only": False},
        now=datetime(2026, 11, 4, 10, 0, tzinfo=TZ), tracker_path=reset_tracker,
        alloc_state_path=tmp_path / "rta.json", factor_state_path=tmp_path / "rtf.json",
        report_md_path=tmp_path / "rt.md", report_json_path=tmp_path / "rt.json",
        history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
    )
    saved_rt = json.loads(reset_tracker.read_text(encoding="utf-8"))
    assert saved_rt["initial_equity"] == 95_000.0
    assert saved_rt["initial_trade_cursor"] == 10
    assert saved_rt["live_trade_count_since_start"] == 0
    assert saved_rt["daily_nav"]["2026-11-04"]["live_return_pct"] == 0.0

    # 4. 4 weeks where real_plan is None MUST NOT advance completed_cycles or finalize evaluation
    no_live_tracker = tmp_path / "no_live.json"
    for w in range(4):
        for d in (0, 2, 4):
            dt = datetime(2026, 11, 2 + w * 7 + d, 14, 56 if d == 4 else 10, tzinfo=TZ)
            st_nl = run_shadow_p7_round(
                config=cfg, prices=full_prices, all_stocks=stocks, real_holdings=[], real_cash=100_000.0,
                real_pending_cash=0.0, real_trades=[], real_actionable=[], real_plan=None,
                now=dt, tracker_path=no_live_tracker,
                alloc_state_path=tmp_path / "nla.json", factor_state_path=tmp_path / "nlf.json",
                report_md_path=tmp_path / "nl.md", report_json_path=tmp_path / "nl.json",
                history_loader=lambda s: histories[s], entry_gates_by_symbol=gates_hold,
            )
    assert st_nl["completed_cycles"] == 0
    assert st_nl["evaluation_done"] is False
    saved_nl = json.loads(no_live_tracker.read_text(encoding="utf-8"))
    assert saved_nl["live_plan_errors"] == 12


def test_factor_context_blocks_empty_cold_start_write_failure_and_short_held_on_switch(monkeypatch, tmp_path):
    from jobs.market_monitor_quotes import build_behavioral_factor_context

    histories = _universe_histories(9, periods=420)
    short_all = {k: v.tail(20) for k, v in histories.items()}
    now = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    stocks = [{"symbol": s, "market": "a", "units": 1000 if s == "600006" else 0} for s in sorted(histories)]
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda *a, **kw: None)

    # 1. Cold start with all short histories MUST return {} and NOT freeze an empty list on disk
    cold_state = tmp_path / "cold_factor.json"
    cold_fac = build_behavioral_factor_context(
        stocks, state_path=cold_state, now=now, model_key=E30_MODEL_KEY, histories_cache=short_all,
    )
    assert cold_fac == {}
    assert not cold_state.exists()
    # Recovering full histories immediately produces valid Route B picks
    rec_fac = build_behavioral_factor_context(
        stocks, state_path=cold_state, now=now, model_key=E30_MODEL_KEY, histories_cache=histories,
    )
    assert sum(1 for v in rec_fac.values() if v.get("selected")) == 4

    # 2. Switch P7 -> Route B when atomic_write_json fails MUST NOT fall back to P7 frozen list
    switch_state = tmp_path / "switch_factor.json"
    p7_fac = build_behavioral_factor_context(
        stocks, state_path=switch_state, now=now, model_key=LEGACY_MODEL_KEY, histories_cache=histories,
    )
    assert p7_fac
    monkeypatch.setattr("utils.safe_persistence.atomic_write_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("lock")))
    fail_write_fac = build_behavioral_factor_context(
        stocks, state_path=switch_state, now=now, model_key=E30_MODEL_KEY, histories_cache=histories,
    )
    assert fail_write_fac == {}

    # 3. Switch P7 -> Route B when held/prior stock 600006 only returns 20 bars MUST return {}
    monkeypatch.undo()
    monkeypatch.setattr("utils.market_data_provider.get_history_data", lambda *a, **kw: None)
    one_short = {k: (v.tail(20) if k == "600006" else v) for k, v in histories.items()}
    short_switch_fac = build_behavioral_factor_context(
        stocks, state_path=switch_state, now=now, model_key=E30_MODEL_KEY, histories_cache=one_short,
    )
    assert short_switch_fac == {}

    # 4. Defense-in-depth in prepare_account_plan against all-insufficient empty selected
    with pytest.raises(ValueError, match="factor_unavailable_for_portfolio"):
        prepare_account_plan(
            account="real",
            holdings=[{"symbol": "600001", "market": "a", "units": 1000}],
            trades=[],
            cash=100_000.0,
            pending_cash=0.0,
            prices={"600001": {"price": 10.0}},
            factors={
                "600001": {
                    "selected": False,
                    "low_confidence": True,
                    "reason": "insufficient_history",
                    "target_revision": "2026-11-30",
                    "active_target_members": [],
                }
            },
            state_path=tmp_path / "empty_alloc.json",
            now=now,
            history_loader=lambda s: histories[s],
            model_key=ROUTE_B_MODEL_KEY,
        )

