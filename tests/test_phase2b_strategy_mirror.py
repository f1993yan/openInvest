from __future__ import annotations

import json
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

from db.account_ledger import AccountLedger
from services.sync_service import (
    build_snapshot_payload,
    build_strategy_mirror_payload,
    create_pairing_session,
)


def _cfg() -> dict:
    return {
        "total_assets": 100000.0,
        "cash": 30000.0,
        "trading_mode": "active_profit",
        "ashare_allocation_model": "ashare_e30_cv_iv_v1",
        "ashare_shadow_model": "ashare_transaction_cost_regularized_v1",
        "holdings": [
            {
                "symbol": "600900",
                "name": "长江电力",
                "market": "a",
                "sector": "公用事业",
                "industry": "水电运营",
                "position_pct": 25.0,
                "cost": 25.0,
                "min_lot_size": 100,
            }
        ],
        "watchlist": [],
    }


def _sample_strategy_files(d: Path) -> dict[str, Path]:
    alloc = d / "ashare_allocation_state.json"
    alloc.write_text(
        json.dumps(
            {
                "version": 2,
                "accounts": {
                    "real": {
                        "account": "real",
                        "revision": "rev-week-1",
                        "week": [2026, 52],
                        "week_key": "2026-W52",
                        "model": "ashare_e30_cv_iv_v1",
                        "model_key": "ashare_e30_cv_iv_v1",
                        "trading_mode": "active_profit",
                        "membership_policy": "e30_cv_iv_v1",
                        "effective_at": "2026-12-21T09:30:00+08:00",
                        "expires_at": "2026-12-25T15:00:00+08:00",
                        "orders": {},
                        "targets": [
                            {"symbol": "600900", "name": "长江电力", "selected": True, "target_weight_pct": 25.0}
                        ],
                    },
                    "committee": {
                        "revision": "comm-secret-rev",
                        "orders": {"600519": {"qty": 100}},
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    tracker = d / "shadow_p7_ab_tracker.json"
    tracker.write_text(
        json.dumps(
            {
                "initialized": True,
                "primary_model": "ashare_e30_cv_iv_v1",
                "shadow_model": "ashare_transaction_cost_regularized_v1",
                "start_date": "2026-12-01",
                "completed_cycles": 1,
                "target_cycles": 4,
                "initial_equity": 100000.0,
                "shadow_cash": 40000.0,
                "shadow_holdings": [{"symbol": "600900", "units": 1000, "avg_cost": 25.0}],
                "shadow_trades": [],
                "daily_snapshots": [
                    {"date": "2026-12-21", "live_equity": 102000.0, "shadow_equity": 101000.0}
                ],
                "operation_diffs": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sh_alloc = d / "shadow_p7_allocation_state.json"
    sh_alloc.write_text(json.dumps({"accounts": {"shadow_p7": {"targets": []}}}), encoding="utf-8")
    sh_factor = d / "shadow_p7_behavioral_factor_state.json"
    sh_factor.write_text(json.dumps({"scores": {"600900": 0.85}}), encoding="utf-8")
    sh_report = d / "route_b_vs_p7_4week_report.json"
    sh_report.write_text(json.dumps({"status": "in_progress", "cycles": 1}), encoding="utf-8")
    primary_factor = d / "behavioral_factor_state.json"
    primary_factor.write_text(
        json.dumps(
            {
                "model": "ashare_e30_v1",
                "rebalance_date": "2026-12-21",
                "targets_effective_at": "2026-12-21T09:30:00+08:00",
                "targets": {
                    "600900": {"selected": True, "target_weight_pct": 25.0},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return {
        "alloc": alloc,
        "primary_factor": primary_factor,
        "tracker": tracker,
        "sh_alloc": sh_alloc,
        "sh_factor": sh_factor,
        "sh_report": sh_report,
    }


def test_phase2b_strategy_mirror_api_ws_and_mobile_readonly_guards(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    android_py = Path(__file__).resolve().parents[1] / "app" / "openinvest-core" / "src" / "main" / "python_android"
    if str(android_py) not in sys.path:
        sys.path.insert(0, str(android_py))
    import phone_engine  # type: ignore

    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg = desktop_dir / "market_monitor_config.json"
    desktop_cfg.write_text(json.dumps(_cfg(), ensure_ascii=False), encoding="utf-8")
    files = _sample_strategy_files(desktop_dir)

    phone_dir = tmp_path / "phone"
    phone_dir.mkdir()
    orig_state = (phone_engine._DATA_DIR, phone_engine._INITIALIZED)
    orig_poll = sync_srv._STREAM_POLL_INTERVAL

    try:
        phone_engine.init_phone_env(str(phone_dir), "active_profit", "algorithm_only", "", "gemini-2.5-pro", "")
        with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
            d_ledger.initialize_from_monitor_config(_cfg())
            sync_srv.set_sync_test_paths(
                ledger=d_ledger,
                config_path=desktop_cfg,
                alloc_state_path=files["alloc"],
                primary_factor_path=files["primary_factor"],
                shadow_tracker_path=files["tracker"],
                shadow_alloc_path=files["sh_alloc"],
                shadow_factor_path=files["sh_factor"],
                shadow_report_path=files["sh_report"],
            )
            sync_srv._STREAM_POLL_INTERVAL = 0.05
            try:
                client = TestClient(sync_srv.app)
                # 1. Auth required on /api/sync/strategy_mirror
                assert client.get("/api/sync/strategy_mirror").status_code == 401

                ro_sess = create_pairing_session(d_ledger, role="mobile_readonly")
                ro_pair = client.post(
                    "/api/sync/pair",
                    json={"pairing_code": ro_sess["pairing_code"], "device_name": "RO-P7-Phone"},
                ).json()
                ro_hdr = {"Authorization": f"Bearer {ro_pair['device_token']}"}

                hs1 = client.get("/api/sync/handshake", headers=ro_hdr).json()
                assert hs1["engine_version"] == "route_b_sync_2b"
                assert hs1["strategy_plan_revision"] == "rev-week-1"
                h1 = hs1["strategy_mirror_hash"]
                assert h1

                m_resp = client.get("/api/sync/strategy_mirror", headers=ro_hdr)
                assert m_resp.status_code == 200
                mirror = m_resp.json()
                assert mirror["mirror_hash"] == h1
                # Committee internals MUST be stripped from mirrored allocation state!
                assert "real" in mirror["ashare_allocation_state"]["accounts"]
                assert "committee" not in mirror["ashare_allocation_state"]["accounts"]

                # Also verify explicit mobile_sync role can GET /api/sync/strategy_mirror
                rw_sess = create_pairing_session(d_ledger, role="mobile_sync")
                rw_pair = client.post(
                    "/api/sync/pair",
                    json={"pairing_code": rw_sess["pairing_code"], "device_name": "RW-P7-Phone"},
                ).json()
                rw_hdr = {"Authorization": f"Bearer {rw_pair['device_token']}"}
                rw_m_resp = client.get("/api/sync/strategy_mirror", headers=rw_hdr)
                assert rw_m_resp.status_code == 200
                assert rw_m_resp.json()["mirror_hash"] == h1

                # 2. Reject installing mirror while unpaired
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps(mirror))
                )["success"] is False

                # Install baseline snapshot first -> pair mobile
                snap = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=files["alloc"])
                snap["device_role"] = "mobile_readonly"
                assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap)))["success"] is True

                # Reject wrong server_id / wrong ledger_epoch / non-dict section
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps({**mirror, "server_id": "wrong"}))
                )["success"] is False
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps({**mirror, "ledger_epoch": "wrong"}))
                )["success"] is False
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps({**mirror, "shadow_p7_ab_tracker": []}))
                )["success"] is False

                # Valid install writes all 6 files & records mirror hash
                inst = json.loads(phone_engine.install_desktop_strategy_mirror_local(json.dumps(mirror)))
                assert inst["success"] is True and inst["plan_revision"] == "rev-week-1"
                assert "behavioral_factor_state.json" in inst["updated_files"]
                assert json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"] == h1

                # Reject missing or null sections without mutating local files or stored hash (P1-02)
                missing_sec = {k: v for k, v in mirror.items() if k != "route_b_vs_p7_report"}
                missing_sec["mirror_hash"] = "bad-missing-hash"
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps(missing_sec))
                )["success"] is False
                null_sec = {**mirror, "behavioral_factor_state": None, "mirror_hash": "bad-null-hash"}
                assert json.loads(
                    phone_engine.install_desktop_strategy_mirror_local(json.dumps(null_sec))
                )["success"] is False
                assert phone_engine._shadow_p7_report_json_path().exists()
                assert json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"] == h1

                # 3. Comparison endpoint reports desktop_mirror authority and consumes mirrored primary factor targets
                cmp_res = json.loads(phone_engine.get_route_b_vs_p7_comparison_local())
                assert cmp_res["success"] is True
                assert cmp_res["authoritative_source"] == "desktop_mirror"
                assert cmp_res["completed_cycles"] == 1
                assert [t["symbol"] for t in cmp_res["route_b_targets"]] == ["600900"]

                # 4. Paired read-only guard: weekly plan, tracker, and primary factor files stay untouched
                orig_alloc_text = phone_engine._allocation_state_path().read_text(encoding="utf-8")
                orig_factor_text = phone_engine._behavioral_state_path().read_text(encoding="utf-8")
                orig_tracker_text = phone_engine._shadow_p7_tracker_path().read_text(encoding="utf-8")
                p_ledger = phone_engine._open_ledger()
                try:
                    plans_out, real_plan, _ = phone_engine._prepare_portfolio_decisions(
                        ledger=p_ledger,
                        cfg=_cfg(),
                        all_stocks=_cfg()["holdings"],
                        prices={"600900": {"price": 26.0, "change_pct": 1.0}},
                        behavioral_factors={},
                        trading_mode="active_profit",
                    )
                    assert real_plan is not None and real_plan["revision"] == "rev-week-1"
                finally:
                    p_ledger.close()
                assert phone_engine._allocation_state_path().read_text(encoding="utf-8") == orig_alloc_text
                assert phone_engine._behavioral_state_path().read_text(encoding="utf-8") == orig_factor_text
                assert phone_engine._shadow_p7_tracker_path().read_text(encoding="utf-8") == orig_tracker_text

                # Direct paired refresh_prices_local & run_full_analysis_local write guards (no network)
                import utils.market_data_provider as mdp
                import jobs.market_monitor_quotes as mmq
                import services.shadow_p7_tracker as sp7

                orig_fetch_prices = mdp.fetch_prices
                orig_get_history = mdp.get_history_data
                orig_build_bf = mmq.build_behavioral_factor_context
                orig_run_p7 = sp7.run_shadow_p7_round
                orig_mtm = phone_engine._update_shadow_p7_mtm_local
                forbidden_calls: list[str] = []
                mdp.fetch_prices = lambda syms: {
                    s: {"price": 26.0, "prev_close": 25.0, "change_pct": 4.0, "name": "长江电力"} for s in syms
                }
                mdp.get_history_data = lambda sym, period="2y": None
                mmq.build_behavioral_factor_context = lambda *a, **kw: forbidden_calls.append("build_bf")
                sp7.run_shadow_p7_round = lambda *a, **kw: forbidden_calls.append("run_p7")
                phone_engine._update_shadow_p7_mtm_local = lambda *a, **kw: forbidden_calls.append("mtm")
                try:
                    rp_res = json.loads(phone_engine.refresh_prices_local())
                    assert rp_res["success"] is True
                    fa_res = json.loads(phone_engine.run_full_analysis_local())
                    assert fa_res["success"] is True
                finally:
                    mdp.fetch_prices = orig_fetch_prices
                    mdp.get_history_data = orig_get_history
                    mmq.build_behavioral_factor_context = orig_build_bf
                    sp7.run_shadow_p7_round = orig_run_p7
                    phone_engine._update_shadow_p7_mtm_local = orig_mtm
                assert forbidden_calls == []
                assert phone_engine._behavioral_state_path().read_text(encoding="utf-8") == orig_factor_text
                assert phone_engine._allocation_state_path().read_text(encoding="utf-8") == orig_alloc_text
                assert phone_engine._shadow_p7_tracker_path().read_text(encoding="utf-8") == orig_tracker_text

                # 5. Clearing report on desktop removes stale local report file upon mirror install
                files["sh_report"].write_text("{}", encoding="utf-8")
                m2 = build_strategy_mirror_payload(
                    d_ledger,
                    config_path=desktop_cfg,
                    alloc_state_path=files["alloc"],
                    primary_factor_path=files["primary_factor"],
                    shadow_tracker_path=files["tracker"],
                    shadow_alloc_path=files["sh_alloc"],
                    shadow_factor_path=files["sh_factor"],
                    shadow_report_path=files["sh_report"],
                )
                assert m2["mirror_hash"] != h1
                assert json.loads(phone_engine.install_desktop_strategy_mirror_local(json.dumps(m2)))["success"] is True
                assert not phone_engine._shadow_p7_report_json_path().exists()

                # 5b. Rollback multi-file install if a midway write fails (P2-02)
                import utils.safe_persistence as sp_mod

                orig_atomic = sp_mod.atomic_write_json
                write_calls = {"n": 0}
                prev_hash = json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"]
                prev_alloc = phone_engine._allocation_state_path().read_text(encoding="utf-8")
                prev_factor = phone_engine._behavioral_state_path().read_text(encoding="utf-8")

                def _fail_second_write(p: Path, obj: dict) -> None:
                    write_calls["n"] += 1
                    if write_calls["n"] == 2:
                        raise OSError("simulated disk error")
                    orig_atomic(p, obj)

                sp_mod.atomic_write_json = _fail_second_write
                try:
                    bad_roll = {
                        **m2,
                        "mirror_hash": "rollback-test-hash",
                        "ashare_allocation_state": {
                            "version": 2,
                            "accounts": {"real": {**m2["ashare_allocation_state"]["accounts"]["real"], "revision": "mutated-rev"}},
                        },
                        "behavioral_factor_state": {
                            **m2["behavioral_factor_state"],
                            "targets": {"600519": {"selected": True, "target_weight_pct": 25.0}},
                        },
                    }
                    assert json.loads(
                        phone_engine.install_desktop_strategy_mirror_local(json.dumps(bad_roll))
                    )["success"] is False
                finally:
                    sp_mod.atomic_write_json = orig_atomic
                assert phone_engine._allocation_state_path().read_text(encoding="utf-8") == prev_alloc
                assert phone_engine._behavioral_state_path().read_text(encoding="utf-8") == prev_factor
                assert json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"] == prev_hash

                # 6. WebSocket sync_hint fires on primary-factor-only update AND updates comparison targets (P1-01)
                with client.websocket_connect("/api/sync/stream", headers=ro_hdr) as ws:
                    conn = ws.receive_json()
                    assert conn["type"] == "connected"
                    assert conn["strategy_mirror_hash"] == m2["mirror_hash"]
                    files["primary_factor"].write_text(
                        json.dumps(
                            {
                                "model": "ashare_e30_v1",
                                "rebalance_date": "2026-12-22",
                                "targets_effective_at": "2026-12-22T09:30:00+08:00",
                                "targets": {
                                    "600519": {"selected": True, "target_weight_pct": 25.0},
                                },
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    hint = ws.receive_json()
                    assert hint["type"] == "sync_hint"
                    assert hint["strategy_mirror_hash"] != m2["mirror_hash"]
                    m3 = client.get("/api/sync/strategy_mirror", headers=ro_hdr).json()
                    assert json.loads(phone_engine.install_desktop_strategy_mirror_local(json.dumps(m3)))["success"] is True
                    cmp3 = json.loads(phone_engine.get_route_b_vs_p7_comparison_local())
                    assert [t["symbol"] for t in cmp3["route_b_targets"]] == ["600519"]

                    # 7. Corrupt desktop strategy JSON returns 503 on mirror endpoint, keeps handshake/WS alive (P2-01)
                    files["sh_report"].write_text("{corrupt-json", encoding="utf-8")
                    assert client.get("/api/sync/strategy_mirror", headers=ro_hdr).status_code == 503
                    hs_corrupt = client.get("/api/sync/handshake", headers=ro_hdr).json()
                    assert hs_corrupt["strategy_mirror_unavailable"] is True
                    assert hs_corrupt["strategy_mirror_hash"] == ""
                    assert json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"] == m3["mirror_hash"]

                    # 8. Filesystem PermissionError during read -> HTTP 503, handshake unavailable, WS revocation still works
                    orig_read_text = Path.read_text

                    def _deny_report_read(self: Path, *a, **kw) -> str:
                        if self == files["sh_report"]:
                            raise PermissionError("simulated access denied")
                        return orig_read_text(self, *a, **kw)

                    Path.read_text = _deny_report_read  # type: ignore[method-assign]
                    try:
                        assert client.get("/api/sync/strategy_mirror", headers=ro_hdr).status_code == 503
                        hs_perm = client.get("/api/sync/handshake", headers=ro_hdr).json()
                        assert hs_perm["strategy_mirror_unavailable"] is True
                        assert hs_perm["strategy_mirror_hash"] == ""
                        assert json.loads(phone_engine.get_sync_state_local())["strategy_mirror_hash"] == m3["mirror_hash"]
                        d_ledger.revoke_device(ro_pair["device_id"])
                        rev_msg = ws.receive_json()
                        assert rev_msg["type"] == "auth_revoked"
                    finally:
                        Path.read_text = orig_read_text  # type: ignore[method-assign]
            finally:
                sync_srv._STREAM_POLL_INTERVAL = orig_poll
                sync_srv._SYNC_LEDGER = None
    finally:
        phone_engine._DATA_DIR = orig_state[0]
        phone_engine._INITIALIZED = orig_state[1]
