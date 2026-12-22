from __future__ import annotations

import builtins
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from db.account_ledger import (
    AccountLedger,
    COMMITTEE_ACCOUNT,
    REAL_ACCOUNT,
    SCHEMA_VERSION,
)
from jobs.trading_mode import normalize_trading_mode
from services.sync_service import (
    build_pull_payload,
    build_snapshot_payload,
    create_pairing_session,
    detect_local_endpoints,
)


def _sample_config() -> dict:
    return {
        "total_assets": 100000.0,
        "cash": 20000.0,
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
            },
            {
                "symbol": "09988",
                "name": "阿里巴巴-W",
                "market": "hk",
                "sector": "互联网",
                "industry": "电商",
                "position_pct": 18.0,
                "cost": 90.0,
                "min_lot_size": 100,
            },
        ],
        "watchlist": [
            {
                "symbol": "000002",
                "name": "万科A",
                "market": "a",
                "sector": "地产",
                "industry": "房地产开发",
                "position_pct": 0.0,
                "cost": 10.0,
                "min_lot_size": 100,
            },
            {
                "symbol": "000063",
                "name": "中兴通讯",
                "market": "a",
                "sector": "通信",
                "industry": "通信设备",
                "position_pct": 0.0,
                "cost": 30.0,
                "min_lot_size": 100,
            }
        ],
    }


def test_phase0_schema_events_and_t2_preservation(tmp_path: Path) -> None:
    cfg = _sample_config()

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ver_row = ledger.conn.execute("PRAGMA user_version").fetchone()
        assert int(ver_row[0]) == SCHEMA_VERSION

        ledger.initialize_from_monitor_config(cfg)
        # HK SELL creates T+2 pending settlement
        trade = ledger.apply_user_trade(
            symbol="09988",
            direction="SELL",
            units=100,
            price=95.0,
            trade_date="2026-12-21",
            op_id="op-sell-hk-1",
        )
        assert trade.server_trade_id == trade.id
        assert trade.op_id == "op-sell-hk-1"
        pending_before = ledger._pending_cash(REAL_ACCOUNT)
        assert pending_before == pytest.approx(9500.0)

        # Updating only available cash preserves existing pending settlement rows
        ledger.correct_cash(REAL_ACCOUNT, 15000.0, t2_pending=None)
        assert ledger._pending_cash(REAL_ACCOUNT) == pytest.approx(9500.0)
        settlements = ledger.conn.execute(
            "SELECT * FROM cash_settlements WHERE account = ? AND status = 'pending'",
            (REAL_ACCOUNT,),
        ).fetchall()
        assert len(settlements) == 1
        assert int(settlements[0]["trade_id"]) == int(trade.id)

        pull = ledger.get_sync_events(since_seq=0, limit=50)
        event_types = [e["event_type"] for e in pull["events"]]
        assert "LEDGER_EPOCH_RESET" in event_types
        assert "TRADE_RECORDED" in event_types
        assert "CASH_CORRECTED" in event_types

        # P1: Sync read methods do not mutate SQLite when metadata already initialized
        changes_before = ledger.conn.total_changes
        _ = ledger.get_sync_handshake()
        _ = ledger.get_sync_snapshot()
        _ = ledger.get_sync_events(since_seq=0, limit=10)
        assert ledger.conn.total_changes == changes_before

        # P1: Executed decision cannot be downgraded even when accepted=True
        dec_id = ledger.record_decision(
            {"symbol": "600900", "verdict": "HOLD", "confidence": 0.7, "suggested_alloc_cny": 0.0},
            account=REAL_ACCOUNT,
            analysis_id="an-1",
            trade_date="2026-12-21",
        )
        ledger.conn.execute(
            "UPDATE decisions SET status = 'executed' WHERE decision_id = ?",
            (dec_id,),
        )
        ledger.conn.commit()
        assert ledger.record_decision_response(dec_id, accepted=True, reason="late") is False
        st_row = ledger.conn.execute(
            "SELECT status FROM decisions WHERE decision_id = ?",
            (dec_id,),
        ).fetchone()
        assert st_row["status"] == "executed"


def test_phase0_delete_holding_non_resurrection_and_backdate_guard(tmp_path: Path) -> None:
    cfg = _sample_config()

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        # Cannot delete holding with positive units
        with pytest.raises(ValueError, match="不能删除持仓标的"):
            ledger.delete_holding(REAL_ACCOUNT, "600900")

        # Delete watchlist item and confirm config sync does not resurrect it
        assert ledger.delete_holding(REAL_ACCOUNT, "000063") is True
        ledger.sync_real_from_monitor_config(cfg)
        syms = {row["symbol"] for row in ledger.list_holdings(REAL_ACCOUNT)}
        assert "000063" not in syms

        # Explicit re-add clears deletion tombstone
        assert (
            ledger.add_holding(
                REAL_ACCOUNT,
                "000063",
                "中兴通讯",
                "a",
                "通信",
                "通信设备",
                0.0,
                30.0,
            )
            is True
        )
        syms_after = {row["symbol"] for row in ledger.list_holdings(REAL_ACCOUNT)}
        assert "000063" in syms_after

        # Backdated trade strictly earlier than an existing trade for same symbol must fail
        ledger.apply_user_trade(
            symbol="600900",
            direction="BUY",
            units=100,
            price=25.0,
            trade_date="2026-12-20",
        )
        with pytest.raises(ValueError, match="禁止乱序跨日补录"):
            ledger.apply_user_trade(
                symbol="600900",
                direction="BUY",
                units=100,
                price=24.0,
                trade_date="2026-12-19",
            )


def test_phase0_trading_mode_dict_and_missing_scripts_fallback(tmp_path: Path) -> None:
    assert normalize_trading_mode({"mode": "cash_recovery", "label": "现金回收"}) == "cash_recovery"
    assert normalize_trading_mode({"value": "active_profit"}) == "active_profit"

    cfg = _sample_config()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    snap_path = tmp_path / "latest_window.json"

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        orig_import = builtins.__import__

        def _blocked_scripts_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "scripts" or str(name).startswith("scripts."):
                raise ImportError("No module named 'scripts'")
            return orig_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=_blocked_scripts_import):
            ledger._publish_account_views(cfg_path, snap_path)
            updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert float(updated_cfg["cash"]) == pytest.approx(20000.0)


def test_phase1a_sync_server_pairing_auth_snapshot_and_pull(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    cfg = _sample_config()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    alloc_path = tmp_path / "ashare_allocation_state.json"
    alloc_path.write_text(
        json.dumps({"accounts": {REAL_ACCOUNT: {"membership_policy": "iv_ntz_top7", "revision": "rev-1"}}}),
        encoding="utf-8",
    )

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        sync_srv.set_sync_test_paths(ledger=ledger, config_path=cfg_path, alloc_state_path=alloc_path)
        try:
            client = TestClient(sync_srv.app)

            # Unauthenticated access -> 401 AUTH_EXPIRED
            r_unauth = client.get("/api/sync/handshake")
            assert r_unauth.status_code == 401
            assert r_unauth.json()["detail"] == "AUTH_EXPIRED"

            # Create pairing session & pair once
            session = create_pairing_session(ledger, port=8766, ttl_seconds=120)
            r_pair = client.post(
                "/api/sync/pair",
                json={"pairing_code": session["pairing_code"], "device_name": "XiaoMi-Test"},
            )
            assert r_pair.status_code == 200
            pair_data = r_pair.json()
            assert pair_data["ok"] is True
            token = pair_data["device_token"]
            device_id = pair_data["device_id"]
            epoch = pair_data["ledger_epoch"]

            # Reusing same single-use code fails
            r_reuse = client.post(
                "/api/sync/pair",
                json={"pairing_code": session["pairing_code"], "device_name": "Other"},
            )
            assert r_reuse.status_code == 401

            headers = {"Authorization": f"Bearer {token}"}
            r_hs = client.get("/api/sync/handshake", headers=headers)
            assert r_hs.status_code == 200
            hs = r_hs.json()
            assert hs["ledger_epoch"] == epoch
            assert hs["trading_mode"] == "active_profit"
            assert hs["membership_policy"] == "iv_ntz_top7"

            # Snapshot
            r_snap = client.get("/api/sync/snapshot?trades_limit=50", headers=headers)
            assert r_snap.status_code == 200
            snap = r_snap.json()
            snap_seq = snap["snapshot_seq"]
            assert snap["ledger_epoch"] == epoch

            # Mutate desktop ledger & incremental pull
            ledger.apply_user_trade(
                symbol="000063",
                direction="BUY",
                units=100,
                price=31.0,
                trade_date="2026-12-21",
                op_id="op-buy-1",
            )
            r_pull = client.get(
                f"/api/sync/pull?since_seq={snap_seq}&expected_epoch={epoch}&limit=100",
                headers=headers,
            )
            assert r_pull.status_code == 200
            pull_data = r_pull.json()
            assert len(pull_data["events"]) == 1
            assert pull_data["events"][0]["event_type"] == "TRADE_RECORDED"

            # Epoch mismatch -> 409
            r_bad_ep = client.get(
                f"/api/sync/pull?since_seq={snap_seq}&expected_epoch=wrong-epoch",
                headers=headers,
            )
            assert r_bad_ep.status_code == 409

            # Cursor expired -> 410 CURSOR_EXPIRED (simulate pruned early events)
            max_seq = int(
                ledger.conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM sync_events WHERE ledger_epoch = ?",
                    (epoch,),
                ).fetchone()["m"]
            )
            ledger.conn.execute(
                "DELETE FROM sync_events WHERE ledger_epoch = ? AND seq < ?",
                (epoch, max_seq),
            )
            ledger.conn.commit()
            if max_seq > 2:
                r_expired_cursor = client.get(
                    f"/api/sync/pull?since_seq=1&expected_epoch={epoch}",
                    headers=headers,
                )
                assert r_expired_cursor.status_code == 410
                assert r_expired_cursor.json()["detail"] == "CURSOR_EXPIRED"

            # Revoke device -> 403 DEVICE_REVOKED
            assert ledger.revoke_device(device_id) is True
            r_revoked = client.get("/api/sync/handshake", headers=headers)
            assert r_revoked.status_code == 403
            assert r_revoked.json()["detail"] == "DEVICE_REVOKED"

            # Expired pairing code check
            expired = ledger.create_pairing_code(ttl_seconds=60)
            past_iso = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="seconds")
            ledger.conn.execute(
                "UPDATE sync_pairing_codes SET expires_at = ? WHERE code_hash = ?",
                (past_iso, ledger._hash_secret(expired["pairing_code"])),
            )
            ledger.conn.commit()
            r_exp = client.post(
                "/api/sync/pair",
                json={"pairing_code": expired["pairing_code"], "device_name": "LatePhone"},
            )
            assert r_exp.status_code == 401
        finally:
            sync_srv._SYNC_LEDGER = None


def test_phase1a_phone_engine_install_snapshot_and_incremental_pull(tmp_path: Path) -> None:
    android_py = Path(__file__).resolve().parents[1] / "app" / "openinvest-core" / "src" / "main" / "python_android"
    if str(android_py) not in sys.path:
        sys.path.insert(0, str(android_py))
    import phone_engine  # type: ignore

    # Prepare isolated desktop DB & config
    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg_path = desktop_dir / "market_monitor_config.json"
    desktop_cfg_path.write_text(json.dumps(_sample_config(), ensure_ascii=False), encoding="utf-8")

    # Prepare isolated phone files dir (empty/default before pairing)
    phone_dir = tmp_path / "phone"
    phone_dir.mkdir()
    orig_phone_state = (
        phone_engine._DATA_DIR,
        phone_engine._INITIALIZED,
    )
    try:
        phone_engine.init_phone_env(
            str(phone_dir),
            "active_profit",
            "algorithm_only",
            "",
            "gemini-2.5-pro",
            "",
        )
        with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
            d_ledger.initialize_from_monitor_config(_sample_config())
            # HK SELL creates T+2 pending settlement; cash remains 20000 while T+2 pending = 9500
            d_ledger.apply_user_trade(
                symbol="09988",
                direction="SELL",
                units=100,
                price=95.0,
                trade_date="2026-12-21",
                op_id="desk-sell-hk-1",
            )
            snap_payload = build_snapshot_payload(
                d_ledger,
                config_path=desktop_cfg_path,
                alloc_state_path=None,
            )
            # Delete 000063 on desktop BEFORE snapshot so deleted_holdings tombstone travels in snapshot
            d_ledger.delete_holding(REAL_ACCOUNT, "000063")
            snap_payload = build_snapshot_payload(
                d_ledger,
                config_path=desktop_cfg_path,
                alloc_state_path=None,
            )
            assert any(dh["symbol"] == "000063" for dh in snap_payload["deleted_holdings"])

            # P0-D: Initial pairing config/view failure inside _publish_account_views restores pre-existing local data!
            pre_ledger = phone_engine._open_ledger()
            try:
                pre_ledger.correct_cash(REAL_ACCOUNT, 5000.0)
                pre_ledger.add_holding(REAL_ACCOUNT, "600519", "贵州茅台", "a", "消费", "白酒", 0.0, 0.0)
                pre_ledger.apply_user_trade(
                    symbol="600519",
                    direction="BUY",
                    units=100,
                    price=10.0,
                    trade_date="2026-12-21",
                )
                pre_trades = pre_ledger.conn.execute("SELECT COUNT(*) FROM trades WHERE account = 'real'").fetchone()[0]
                pre_holdings = pre_ledger.conn.execute("SELECT COUNT(*) FROM holdings WHERE account = 'real'").fetchone()[0]
                pre_cash = pre_ledger.account_summary(REAL_ACCOUNT)["cash_cny"]
            finally:
                pre_ledger.close()
            assert pre_trades == 1 and pre_cash == pytest.approx(4000.0)
            with patch.object(AccountLedger, "_publish_account_views", side_effect=RuntimeError("disk full")):
                init_fail_snap = json.loads(
                    phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_payload, ensure_ascii=False))
                )
                assert init_fail_snap["success"] is False
                post_fail_state = json.loads(phone_engine.get_sync_state_local())
                assert post_fail_state["paired"] is False
                assert post_fail_state["cash_cny"] == pytest.approx(pre_cash)
                post_ledger = phone_engine._open_ledger()
                try:
                    post_trades = post_ledger.conn.execute("SELECT COUNT(*) FROM trades WHERE account = 'real'").fetchone()[0]
                    post_holdings = post_ledger.conn.execute("SELECT COUNT(*) FROM holdings WHERE account = 'real'").fetchone()[0]
                finally:
                    post_ledger.close()
                assert post_trades == pre_trades
                assert post_holdings == pre_holdings

            install_res = json.loads(
                phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_payload, ensure_ascii=False))
            )
            assert install_res["success"] is True
            assert install_res["last_synced_seq"] == snap_payload["snapshot_seq"]

            state_after_snap = json.loads(phone_engine.get_sync_state_local())
            assert state_after_snap["paired"] is True
            assert state_after_snap["desktop_server_id"] == snap_payload["server_id"]
            assert state_after_snap["cash_cny"] == pytest.approx(20000.0)
            assert state_after_snap["t2_pending_cash_cny"] == pytest.approx(9500.0)

            # P0: Paired mirror rejects ALL local writes (trades, cash, holdings, watchlist, import)
            # Use a 0-unit watchlist symbol (000002) so we specifically exercise the paired read-only guard.
            del_wl_res = json.loads(phone_engine.delete_from_watchlist_local("000002"))
            assert del_wl_res["success"] is False
            assert "只读镜像" in del_wl_res["error"]
            assert json.loads(phone_engine.execute_trade_local("600900", "BUY", 100, 25.0))["success"] is False
            assert json.loads(phone_engine.correct_cash_local(12345.0))["success"] is False
            assert json.loads(phone_engine.add_to_watchlist_local("000001", "平安银行"))["success"] is False
            assert json.loads(phone_engine.update_holding_local("600900", 100, 25.0, False))["success"] is False
            assert json.loads(phone_engine.import_config_local(json.dumps(_sample_config())))["success"] is False

            # P1-5: Snapshot recovery failure on an ALREADY-paired device keeps paired mirror write protection!
            with patch.object(AccountLedger, "_publish_account_views", side_effect=RuntimeError("disk full")):
                fail_snap = json.loads(
                    phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_payload, ensure_ascii=False))
                )
                assert fail_snap["success"] is False
                assert json.loads(phone_engine.get_sync_state_local())["paired"] is True
                assert json.loads(phone_engine.correct_cash_local(12345.0))["success"] is False

            # Restore clean snapshot before proceeding with mirror restart & event tests
            assert json.loads(
                phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_payload, ensure_ascii=False))
            )["success"] is True

            # P0: Paired restart (init_phone_env) does NOT resurrect deleted symbols from config
            phone_engine.init_phone_env(
                str(phone_dir),
                "active_profit",
                "algorithm_only",
                "",
                "gemini-2.5-pro",
                "",
            )
            with AccountLedger(str(phone_dir / "accounts.db")) as p_ledger:
                assert p_ledger._pending_cash(REAL_ACCOUNT) == pytest.approx(9500.0)
                tomb = p_ledger.conn.execute(
                    "SELECT 1 FROM deleted_holdings WHERE account = 'real' AND symbol = '000063'"
                ).fetchone()
                assert tomb is not None
                syms_after_restart = {r["symbol"] for r in p_ledger.list_holdings(REAL_ACCOUNT)}
                assert "000063" not in syms_after_restart
                p_ledger.conn.execute(
                    "UPDATE cash_settlements SET settle_date = '2020-01-01' WHERE account = 'real'"
                )
                p_ledger.conn.commit()
                p_sum = p_ledger.account_summary(REAL_ACCOUNT)
                assert p_sum["cash_cny"] == pytest.approx(20000.0)
                assert p_sum["t2_pending_cash_cny"] == pytest.approx(9500.0)

            # Desktop adds+buys a new HK stock, then incremental pull applies cleanly
            d_ledger.add_holding(
                REAL_ACCOUNT,
                "00700",
                "腾讯控股",
                "hk",
                "互联网",
                "社交娱乐",
                0.0,
                50.0,
                min_lot_size=100,
            )
            d_ledger.apply_user_trade(
                symbol="00700",
                direction="BUY",
                units=100,
                price=50.0,
                trade_date="2026-12-21",
                op_id="desk-hk-buy-1",
            )
            pull_payload = build_pull_payload(
                d_ledger,
                since_seq=snap_payload["snapshot_seq"],
                expected_epoch=snap_payload["ledger_epoch"],
            )
            apply_res = json.loads(
                phone_engine.apply_desktop_sync_events_local(json.dumps(pull_payload, ensure_ascii=False))
            )
            assert apply_res["success"] is True
            assert apply_res["needs_full_snapshot"] is False
            assert apply_res["applied_count"] == len(pull_payload["events"])
            assert apply_res["last_synced_seq"] == pull_payload["high_watermark"]

            # P0-2: Incremental TRADE_RECORDED re-entering previously deleted symbol clears tombstone
            d_ledger.apply_user_trade(
                symbol="000063",
                direction="BUY",
                units=100,
                price=30.0,
                trade_date="2026-12-21",
                op_id="desk-reenter-000063",
            )
            reenter_pull = build_pull_payload(
                d_ledger,
                since_seq=apply_res["last_synced_seq"],
                expected_epoch=snap_payload["ledger_epoch"],
            )
            reenter_res = json.loads(
                phone_engine.apply_desktop_sync_events_local(json.dumps(reenter_pull, ensure_ascii=False))
            )
            assert reenter_res["success"] is True
            assert reenter_res["needs_full_snapshot"] is False
            with AccountLedger(str(phone_dir / "accounts.db")) as p_ledger:
                tomb2 = p_ledger.conn.execute(
                    "SELECT 1 FROM deleted_holdings WHERE account = 'real' AND symbol = '000063'"
                ).fetchone()
                assert tomb2 is None

            # P1-1: Valid settlement ID with wrong post-settlement t2_pending_cash_cny triggers rollback + full snapshot
            valid_sid = int(snap_payload["cash_settlements"][0]["id"])
            pre_mismatch_seq = reenter_res["last_synced_seq"]
            mixed_pull = {
                "server_id": snap_payload["server_id"],
                "ledger_epoch": snap_payload["ledger_epoch"],
                "has_more": True,
                "events": [
                    {
                        "seq": pre_mismatch_seq + 1,
                        "event_type": "CASH_CORRECTED",
                        "account": "real",
                        "account_version": 99,
                        "payload": {"cash_cny": 18000.0, "t2_pending_cash_cny": 9500.0},
                    },
                    {
                        "seq": pre_mismatch_seq + 2,
                        "event_type": "CASH_SETTLED",
                        "account": "real",
                        "account_version": 100,
                        "payload": {
                            "settlement_ids": [valid_sid],
                            "cash_cny": 27500.0,
                            "t2_pending_cash_cny": 8888.0,
                        },
                    },
                ],
            }
            mismatch_res = json.loads(
                phone_engine.apply_desktop_sync_events_local(json.dumps(mixed_pull, ensure_ascii=False))
            )
            assert mismatch_res["success"] is True
            assert mismatch_res["needs_full_snapshot"] is True
            assert mismatch_res["applied_count"] == 0
            assert mismatch_res["last_synced_seq"] == pre_mismatch_seq
            assert json.loads(phone_engine.get_sync_state_local())["cash_cny"] == pytest.approx(12000.0)

            # P0-2: Emptied desktop snapshot clears stale snapshot rows completely
            empty_snap = {
                **snap_payload,
                "snapshot_seq": pre_mismatch_seq + 5,
                "account_version": 101,
                "cash_cny": 50000.0,
                "t2_pending_cash_cny": 0.0,
                "holdings": [],
                "cash_settlements": [],
                "deleted_holdings": [{"symbol": "600900", "deleted_at": "2026-12-21T12:00:00"}],
                "trades": [],
            }
            empty_res = json.loads(
                phone_engine.install_desktop_sync_snapshot_local(json.dumps(empty_snap, ensure_ascii=False))
            )
            assert empty_res["success"] is True
            assert empty_res["snapshot"]["rows"] == []

            # Desktop settle_due_cash includes t2_pending_cash_cny in CASH_SETTLED event
            d_ledger.conn.execute(
                "UPDATE cash_settlements SET settle_date = '2026-12-21' WHERE account = 'real' AND status = 'pending'"
            )
            d_ledger.conn.commit()
            d_ledger.settle_due_cash(account=REAL_ACCOUNT, today="2026-12-21")
            settled_pull = build_pull_payload(
                d_ledger,
                since_seq=reenter_res["last_synced_seq"],
                expected_epoch=snap_payload["ledger_epoch"],
            )
            settled_events = [e for e in settled_pull["events"] if e["event_type"] == "CASH_SETTLED"]
            assert len(settled_events) == 1
            assert settled_events[0]["payload"]["t2_pending_cash_cny"] == pytest.approx(0.0)

            # Unpairing cleanly restores standalone write capability
            assert json.loads(phone_engine.clear_sync_metadata_local())["paired"] is False
            assert json.loads(phone_engine.correct_cash_local(16000.0))["success"] is True
    finally:
        phone_engine._DATA_DIR = orig_phone_state[0]
        phone_engine._INITIALIZED = orig_phone_state[1]


def test_detect_local_endpoints_classifies_lan_and_tailscale() -> None:
    with patch("socket.gethostbyname_ex", return_value=("host", [], ["192.168.1.50", "100.88.12.34", "127.0.0.1"])), \
         patch("subprocess.run", side_effect=OSError("no tailscale cli")):
        endpoints = detect_local_endpoints(port=8766)
    urls = {(e["kind"], e["url"]) for e in endpoints}
    assert ("lan", "http://192.168.1.50:8766") in urls
    assert ("tailscale", "http://100.88.12.34:8766") in urls
