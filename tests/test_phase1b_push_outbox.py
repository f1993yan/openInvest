from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

from db.account_ledger import AccountLedger, REAL_ACCOUNT
from services.sync_service import (
    build_pull_payload,
    build_snapshot_payload,
    create_pairing_session,
)


def _cfg() -> dict:
    return {
        "total_assets": 100000.0,
        "cash": 30000.0,
        "trading_mode": "active_profit",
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


def test_phase1b_push_rbac_epoch_and_idempotency(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    cfg = _cfg()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        sync_srv.set_sync_test_paths(ledger=ledger, config_path=cfg_path, alloc_state_path=tmp_path / "alloc.json")
        try:
            client = TestClient(sync_srv.app)

            # Pair a mobile_readonly device first -> push must return 403 WRITE_FORBIDDEN
            ro_sess = create_pairing_session(ledger, role="mobile_readonly")
            ro_pair = client.post(
                "/api/sync/pair",
                json={"pairing_code": ro_sess["pairing_code"], "device_name": "RO-Phone"},
            ).json()
            ro_hdr = {"Authorization": f"Bearer {ro_pair['device_token']}"}
            epoch = ro_pair["ledger_epoch"]

            push_payload = {
                "ledger_epoch": epoch,
                "operations": [
                    {
                        "op_id": "op-ro-1",
                        "device_seq": 1,
                        "op_type": "ADD_WATCHLIST",
                        "account": "real",
                        "base_account_version": 1,
                        "payload": {"symbol": "000001", "name": "平安银行", "market": "a"},
                    }
                ],
            }
            r_forbid = client.post("/api/sync/push", headers=ro_hdr, json=push_payload)
            assert r_forbid.status_code == 403
            assert r_forbid.json()["detail"] == "WRITE_FORBIDDEN"

            # Promote device to mobile_sync -> handshake shows push_enabled=True & push succeeds
            assert ledger.set_device_role(ro_pair["device_id"], "mobile_sync") is True
            hs = client.get("/api/sync/handshake", headers=ro_hdr).json()
            assert hs["device_role"] == "mobile_sync"
            assert hs["push_enabled"] is True

            # Wrong epoch -> 409
            r_bad_ep = client.post(
                "/api/sync/push",
                headers=ro_hdr,
                json={**push_payload, "ledger_epoch": "wrong-epoch"},
            )
            assert r_bad_ep.status_code == 409

            # Valid push + idempotent retry + mismatched reuse
            today_iso = date.today().isoformat()
            fill_op = {
                "op_id": "op-fill-1",
                "device_seq": 1,
                "op_type": "RECORD_MANUAL_FILL",
                "account": "real",
                "base_account_version": 1,
                "payload": {
                    "symbol": "000063",
                    "market": "a",
                    "direction": "BUY",
                    "units": 100,
                    "price": 30.0,
                    "trade_date": today_iso,
                },
            }
            r1 = client.post("/api/sync/push", headers=ro_hdr, json={"ledger_epoch": epoch, "operations": [fill_op]})
            assert r1.status_code == 200
            res1 = r1.json()["results"][0]
            assert res1["status"] == "APPLIED"
            srv_tid = res1["server_trade_id"]

            # Replay same op_id across retry -> ALREADY_APPLIED, cash deducted only once
            r2 = client.post("/api/sync/push", headers=ro_hdr, json={"ledger_epoch": epoch, "operations": [fill_op]})
            assert r2.status_code == 200
            res2 = r2.json()["results"][0]
            assert res2["status"] == "ALREADY_APPLIED"
            assert res2["server_trade_id"] == srv_tid
            assert ledger.account_summary(REAL_ACCOUNT)["cash_cny"] == pytest.approx(27000.0)

            # Reuse same op_id with altered price -> CONFLICT / IDEMPOTENCY_MISMATCH
            bad_retry = {
                **fill_op,
                "payload": {**fill_op["payload"], "price": 29.0},
            }
            r3 = client.post("/api/sync/push", headers=ro_hdr, json={"ledger_epoch": epoch, "operations": [bad_retry]})
            assert r3.status_code == 200
            assert r3.json()["results"][0]["status"] == "CONFLICT"
            assert r3.json()["results"][0]["error_code"] == "IDEMPOTENCY_MISMATCH"
        finally:
            sync_srv._SYNC_LEDGER = None


def test_phase1b_conflicts_t1_t2_and_version_protection(tmp_path: Path) -> None:
    cfg = _cfg()
    today_iso = date.today().isoformat()
    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        epoch = ledger.get_sync_handshake()["ledger_epoch"]
        v0 = ledger.get_sync_handshake()["account_versions"]["real"]

        # Desktop executes a trade, bumping version v0 -> v0+1
        ledger.apply_user_trade(
            symbol="600900",
            direction="BUY",
            units=100,
            price=25.0,
            trade_date=today_iso,
        )
        # Mobile tries stale CORRECT_CASH using old version v0 -> VERSION_CONFLICT (no LWW overwrite)
        res_cash = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-cash-stale",
                    "op_type": "CORRECT_CASH",
                    "account": "real",
                    "base_account_version": v0,
                    "payload": {"cash_cny": 99999.0},
                }
            ],
        )["results"][0]
        assert res_cash["status"] == "CONFLICT"
        assert res_cash["error_code"] == "VERSION_CONFLICT"
        assert ledger.account_summary(REAL_ACCOUNT)["cash_cny"] == pytest.approx(27500.0)

        # Mobile pushes huge BUY exceeding cash -> INSUFFICIENT_CASH
        res_buy = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-too-big",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": v0 + 1,
                    "payload": {
                        "symbol": "000063",
                        "market": "a",
                        "direction": "BUY",
                        "units": 2000,
                        "price": 30.0,
                        "trade_date": today_iso,
                    },
                }
            ],
        )["results"][0]
        assert res_buy["status"] == "CONFLICT"
        assert res_buy["error_code"] == "INSUFFICIENT_CASH"

        # A-share same-day buy + sell -> T+1 violation conflict
        res_t1 = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-buy-a",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": v0 + 1,
                    "payload": {
                        "symbol": "000063",
                        "market": "a",
                        "direction": "BUY",
                        "units": 100,
                        "price": 30.0,
                        "trade_date": today_iso,
                    },
                },
                {
                    "op_id": "op-sell-t1",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": v0 + 2,
                    "payload": {
                        "symbol": "000063",
                        "market": "a",
                        "direction": "SELL",
                        "units": 100,
                        "price": 31.0,
                        "trade_date": today_iso,
                    },
                },
            ],
        )["results"]
        assert res_t1[0]["status"] == "APPLIED"
        assert res_t1[1]["status"] == "CONFLICT"
        assert res_t1[1]["error_code"] == "T1_VIOLATION"

        # Delete holding with units > 0 -> HOLDING_NONZERO conflict
        cur_v = ledger.get_sync_handshake()["account_versions"]["real"]
        res_del = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-del-held",
                    "op_type": "DELETE_WATCHLIST",
                    "account": "real",
                    "base_account_version": cur_v,
                    "payload": {"symbol": "600900"},
                }
            ],
        )["results"][0]
        assert res_del["status"] == "CONFLICT"
        assert res_del["error_code"] == "HOLDING_NONZERO"

        # HK sell creates T+2 cash, then RELEASE_T2_CASH releases once and is idempotent
        res_hk_sell = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-hk-sell",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": cur_v,
                    "payload": {
                        "symbol": "09988",
                        "market": "hk",
                        "direction": "SELL",
                        "units": 100,
                        "price": 95.0,
                        "trade_date": today_iso,
                    },
                }
            ],
        )["results"][0]
        assert res_hk_sell["status"] == "APPLIED"
        v_rel = res_hk_sell["account_version"]
        cash_before_rel = ledger.account_summary(REAL_ACCOUNT)["cash_cny"]
        assert ledger._pending_cash(REAL_ACCOUNT) == pytest.approx(9500.0)

        rel_op = {
            "op_id": "op-rel-t2",
            "op_type": "RELEASE_T2_CASH",
            "account": "real",
            "base_account_version": v_rel,
            "payload": {},
        }
        r_rel1 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[rel_op])["results"][0]
        assert r_rel1["status"] == "APPLIED"
        assert ledger.account_summary(REAL_ACCOUNT)["cash_cny"] == pytest.approx(cash_before_rel + 9500.0)
        assert ledger._pending_cash(REAL_ACCOUNT) == pytest.approx(0.0)

        r_rel2 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[rel_op])["results"][0]
        assert r_rel2["status"] == "ALREADY_APPLIED"
        assert ledger.account_summary(REAL_ACCOUNT)["cash_cny"] == pytest.approx(cash_before_rel + 9500.0)


def test_phase1b_mobile_outbox_end_to_end_and_recovery(tmp_path: Path) -> None:
    android_py = Path(__file__).resolve().parents[1] / "app" / "openinvest-core" / "src" / "main" / "python_android"
    if str(android_py) not in sys.path:
        sys.path.insert(0, str(android_py))
    import phone_engine  # type: ignore

    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg = desktop_dir / "market_monitor_config.json"
    desktop_cfg.write_text(json.dumps(_cfg(), ensure_ascii=False), encoding="utf-8")

    phone_dir = tmp_path / "phone"
    phone_dir.mkdir()
    orig_state = (phone_engine._DATA_DIR, phone_engine._INITIALIZED)

    try:
        phone_engine.init_phone_env(str(phone_dir), "active_profit", "algorithm_only", "", "gemini-2.5-pro", "")
        with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
            d_ledger.initialize_from_monitor_config(_cfg())
            snap = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            snap["device_role"] = "mobile_sync"
            assert json.loads(
                phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap, ensure_ascii=False))
            )["success"] is True

            # Queue offline operations in mobile_sync mode (confirmed SQLite mirror stays untouched)
            t_res = json.loads(
                phone_engine.execute_trade_local(
                    symbol="000063",
                    direction="BUY",
                    units=100,
                    price=30.0,
                    market="a",
                    op_id="mob-buy-1",
                )
            )
            assert t_res["success"] is True and t_res["queued"] is True

            w_res = json.loads(
                phone_engine.add_to_watchlist_local("000001", "平安银行", "银行", "a", op_id="mob-wl-1")
            )
            assert w_res["success"] is True and w_res["queued"] is True

            # Still blocks destructive LWW update_holding / import_config when paired in mobile_sync
            assert json.loads(phone_engine.update_holding_local("600900", 100, 25.0, False))["success"] is False
            assert json.loads(phone_engine.import_config_local(json.dumps(_cfg())))["success"] is False

            # Installing a fresh baseline snapshot NEVER wipes unconfirmed PENDING outbox items!
            snap2 = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            assert json.loads(
                phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap2, ensure_ascii=False))
            )["success"] is True
            outbox = json.loads(phone_engine.get_pending_outbox_local())
            assert outbox["pending_count"] == 2

            # Push pending items -> desktop applies -> Pull converges & auto-ACKs outbox!
            push_res = d_ledger.apply_sync_push_batch(
                device_id="dev-mob",
                ledger_epoch=snap["ledger_epoch"],
                operations=outbox["items"],
            )
            assert all(r["status"] == "APPLIED" for r in push_res["results"])

            pull_res = build_pull_payload(
                d_ledger,
                since_seq=snap["snapshot_seq"],
                expected_epoch=snap["ledger_epoch"],
            )
            apply_res = json.loads(
                phone_engine.apply_desktop_sync_events_local(json.dumps(pull_res, ensure_ascii=False))
            )
            assert apply_res["success"] is True
            outbox_after = json.loads(phone_engine.get_pending_outbox_local())
            assert outbox_after["pending_count"] == 0
            assert json.loads(phone_engine.get_sync_state_local())["cash_cny"] == pytest.approx(27000.0)

            # Enqueue stale cash correction -> push -> CONFLICT -> retry_outbox_op + dismiss_outbox_op
            cur_st = json.loads(phone_engine.get_sync_state_local())
            c_res = json.loads(
                phone_engine.correct_cash_local(
                    99999.0,
                    op_id="mob-cash-bad",
                    base_account_version=cur_st["desktop_account_version"],
                    expected_server_id=cur_st["desktop_server_id"],
                    expected_ledger_epoch=cur_st["desktop_ledger_epoch"],
                )
            )
            assert c_res["queued"] is True
            # Force bump desktop version so stale cash hits VERSION_CONFLICT
            d_ledger.correct_cash(REAL_ACCOUNT, 26000.0)
            outbox_c = json.loads(phone_engine.get_pending_outbox_local())
            push_c = d_ledger.apply_sync_push_batch(
                device_id="dev-mob",
                ledger_epoch=snap["ledger_epoch"],
                operations=[i for i in outbox_c["items"] if i["op_id"] == "mob-cash-bad"],
            )
            assert push_c["results"][0]["status"] == "CONFLICT"
            mark_res = json.loads(phone_engine.mark_outbox_push_results_local(json.dumps(push_c, ensure_ascii=False)))
            assert mark_res["conflicts"] == 1
            assert json.loads(phone_engine.get_pending_outbox_local())["conflict_count"] == 1

            assert json.loads(phone_engine.retry_outbox_op_local("mob-cash-bad"))["requeued"] is True
            assert json.loads(phone_engine.dismiss_outbox_op_local("mob-cash-bad"))["deleted"] is True
            assert json.loads(phone_engine.get_pending_outbox_local())["pending_count"] == 0
    finally:
        phone_engine._DATA_DIR = orig_state[0]
        phone_engine._INITIALIZED = orig_state[1]


def test_phase1b_missing_stale_versions_idempotency_and_mixed_batches(tmp_path: Path) -> None:
    today_iso = date.today().isoformat()
    cfg = _cfg()
    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        epoch = ledger.get_sync_handshake()["ledger_epoch"]
        v0 = ledger.get_sync_handshake()["account_versions"]["real"]

        # 1. Missing or non-positive base_account_version must be rejected on CORRECT_CASH / RELEASE_T2_CASH / DELETE_WATCHLIST
        missing_ver_res = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {"op_id": "op-miss-cash", "op_type": "CORRECT_CASH", "account": "real", "payload": {"cash_cny": 100.0}},
                {"op_id": "op-miss-rel", "op_type": "RELEASE_T2_CASH", "account": "real", "base_account_version": 0, "payload": {}},
                {"op_id": "op-miss-del", "op_type": "DELETE_WATCHLIST", "account": "real", "base_account_version": None, "payload": {"symbol": "000063"}},
            ],
        )["results"]
        assert [r["status"] for r in missing_ver_res] == ["INVALID_PAYLOAD", "INVALID_PAYLOAD", "INVALID_PAYLOAD"]
        assert [r["error_code"] for r in missing_ver_res] == ["INVALID_PAYLOAD", "INVALID_PAYLOAD", "INVALID_PAYLOAD"]

        # 2. Malformed payload mixed with valid op -> malformed is INVALID_PAYLOAD without aborting valid op
        mixed_res = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {"op_id": "op-malformed-cash", "op_type": "CORRECT_CASH", "account": "real", "base_account_version": v0, "payload": {"cash_cny": None}},
                {"op_id": "op-valid-wl", "op_type": "ADD_WATCHLIST", "account": "real", "base_account_version": v0, "payload": {"symbol": "000001", "name": "平安银行", "sector": "银行", "market": "a"}},
            ],
        )["results"]
        assert mixed_res[0]["status"] == "INVALID_PAYLOAD" and mixed_res[0]["error_code"] == "INVALID_PAYLOAD"
        assert mixed_res[1]["status"] == "APPLIED"

        # 3. Changed ADD_WATCHLIST metadata under existing op_id -> IDEMPOTENCY_MISMATCH
        wl_mismatch = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {"op_id": "op-valid-wl", "op_type": "ADD_WATCHLIST", "account": "real", "base_account_version": v0, "payload": {"symbol": "000001", "name": "平安银行改", "sector": "银行", "market": "a"}},
            ],
        )["results"][0]
        assert wl_mismatch["status"] == "CONFLICT"
        assert wl_mismatch["error_code"] == "IDEMPOTENCY_MISMATCH"

        # 4. Stale DELETE_WATCHLIST and stale RELEASE_T2_CASH -> VERSION_CONFLICT
        v_now = ledger.get_sync_handshake()["account_versions"]["real"]
        stale_res = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {"op_id": "op-stale-del", "op_type": "DELETE_WATCHLIST", "account": "real", "base_account_version": v_now - 1, "payload": {"symbol": "000063"}},
                {"op_id": "op-stale-rel", "op_type": "RELEASE_T2_CASH", "account": "real", "base_account_version": v_now - 1, "payload": {}},
            ],
        )["results"]
        assert all(r["status"] == "CONFLICT" and r["error_code"] == "VERSION_CONFLICT" for r in stale_res)

        # 5. Legacy decision_id / idempotency_key hit registers new op_id in sync_operations
        ledger.apply_user_trade(
            symbol="000063",
            direction="BUY",
            units=100,
            price=30.0,
            trade_date=today_iso,
            decision_id="dec-legacy-123",
        )
        v_leg = ledger.get_sync_handshake()["account_versions"]["real"]
        leg_op = {
            "op_id": "op-new-for-legacy",
            "op_type": "RECORD_MANUAL_FILL",
            "account": "real",
            "base_account_version": v_leg,
            "payload": {
                "symbol": "000063",
                "market": "a",
                "direction": "BUY",
                "units": 100,
                "price": 30.0,
                "trade_date": today_iso,
                "decision_id": "dec-legacy-123",
            },
        }
        r_leg1 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[leg_op])["results"][0]
        assert r_leg1["status"] == "ALREADY_APPLIED"
        assert r_leg1["server_seq"] is not None
        reg_row = ledger.conn.execute(
            "SELECT op_id, status, last_event_seq FROM sync_operations WHERE op_id = ?",
            ("op-new-for-legacy",),
        ).fetchone()
        assert reg_row is not None and reg_row["status"] == "APPLIED" and reg_row["last_event_seq"] is not None
        r_leg2 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[leg_op])["results"][0]
        assert r_leg2["status"] == "ALREADY_APPLIED"

        # Legacy alias with changed note/executed_at -> IDEMPOTENCY_MISMATCH
        leg_note_bad = {
            **leg_op,
            "op_id": "op-new-for-legacy-badnote",
            "payload": {**leg_op["payload"], "note": "tampered"},
        }
        r_leg_bad = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[leg_note_bad])["results"][0]
        assert r_leg_bad["status"] == "CONFLICT" and r_leg_bad["error_code"] == "IDEMPOTENCY_MISMATCH"

        # 6. RECORD_MANUAL_FILL note mismatch under same op_id -> IDEMPOTENCY_MISMATCH
        v_trade = ledger.get_sync_handshake()["account_versions"]["real"]
        base_trade = {
            "op_id": "op-note-check",
            "op_type": "RECORD_MANUAL_FILL",
            "account": "real",
            "base_account_version": v_trade,
            "payload": {
                "symbol": "000063",
                "market": "a",
                "direction": "BUY",
                "units": 100,
                "price": 30.0,
                "trade_date": today_iso,
                "note": "alpha",
            },
        }
        assert ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[base_trade])["results"][0]["status"] == "APPLIED"
        note_changed = {**base_trade, "payload": {**base_trade["payload"], "note": "beta"}}
        r_note = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=[note_changed])["results"][0]
        assert r_note["status"] == "CONFLICT" and r_note["error_code"] == "IDEMPOTENCY_MISMATCH"

        # 7. INSUFFICIENT_HOLDINGS & BACKDATE_CONFLICT
        v_conf = ledger.get_sync_handshake()["account_versions"]["real"]
        conf_ops = ledger.apply_sync_push_batch(
            device_id="dev-1",
            ledger_epoch=epoch,
            operations=[
                {
                    "op_id": "op-oversell",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": v_conf,
                    "payload": {"symbol": "09988", "market": "hk", "direction": "SELL", "units": 999999, "price": 90.0, "trade_date": today_iso},
                },
                {
                    "op_id": "op-backdate",
                    "op_type": "RECORD_MANUAL_FILL",
                    "account": "real",
                    "base_account_version": v_conf,
                    "payload": {"symbol": "000063", "market": "a", "direction": "BUY", "units": 100, "price": 30.0, "trade_date": "2020-01-01"},
                },
            ],
        )["results"]
        assert conf_ops[0]["status"] == "CONFLICT" and conf_ops[0]["error_code"] == "INSUFFICIENT_HOLDINGS"
        assert conf_ops[1]["status"] == "CONFLICT" and conf_ops[1]["error_code"] == "BACKDATE_CONFLICT"

        # 8. Multi-chunk (>50 ops) push succeeds cleanly
        v_bulk = ledger.get_sync_handshake()["account_versions"]["real"]
        bulk_ops = [
            {
                "op_id": f"op-bulk-{i}",
                "op_type": "ADD_WATCHLIST",
                "account": "real",
                "base_account_version": v_bulk,
                "payload": {"symbol": f"60{i:04d}", "name": f"测试{i}", "market": "a"},
            }
            for i in range(65)
        ]
        res_bulk_1 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=bulk_ops[:50])["results"]
        res_bulk_2 = ledger.apply_sync_push_batch(device_id="dev-1", ledger_epoch=epoch, operations=bulk_ops[50:])["results"]
        assert len(res_bulk_1) == 50 and all(r["status"] == "APPLIED" for r in res_bulk_1)
        assert len(res_bulk_2) == 15 and all(r["status"] == "APPLIED" for r in res_bulk_2)


def test_phase1b_mobile_edge_cases_epoch_mixed_streams_auth_and_snapshot_failure(tmp_path: Path) -> None:
    android_py = Path(__file__).resolve().parents[1] / "app" / "openinvest-core" / "src" / "main" / "python_android"
    if str(android_py) not in sys.path:
        sys.path.insert(0, str(android_py))
    import phone_engine  # type: ignore

    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg = desktop_dir / "market_monitor_config.json"
    desktop_cfg.write_text(json.dumps(_cfg(), ensure_ascii=False), encoding="utf-8")

    phone_dir = tmp_path / "phone"
    phone_dir.mkdir()
    orig_state = (phone_engine._DATA_DIR, phone_engine._INITIALIZED)

    try:
        phone_engine.init_phone_env(str(phone_dir), "active_profit", "algorithm_only", "", "gemini-2.5-pro", "")
        with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
            d_ledger.initialize_from_monitor_config(_cfg())
            snap = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            snap["device_role"] = "mobile_sync"
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap)))["success"] is True

            # 1. Mixed real + committee events with divergent versions + matching committee op_id!
            d_ledger.correct_cash(REAL_ACCOUNT, 28000.0)
            d_ledger.correct_cash(REAL_ACCOUNT, 28100.0)
            d_ledger.correct_cash(REAL_ACCOUNT, 28200.0)
            assert json.loads(
                phone_engine.add_to_watchlist_local("000003", "PT金田A", market="a", op_id="op-comm-collide")
            )["queued"] is True
            d_ledger.add_holding("committee", "600519", "贵州茅台", "a", "消费", "白酒", 100, 1500.0, op_id="op-comm-collide")
            pull = build_pull_payload(d_ledger, since_seq=snap["snapshot_seq"], expected_epoch=snap["ledger_epoch"])
            apply_res = json.loads(phone_engine.apply_desktop_sync_events_local(json.dumps(pull)))
            assert apply_res["success"] is True
            vers = d_ledger.get_sync_handshake()["account_versions"]
            assert vers["real"] > vers["committee"]
            st_after_pull = json.loads(phone_engine.get_sync_state_local())
            assert st_after_pull["desktop_account_version"] == vers["real"]
            collide_row = [i for i in json.loads(phone_engine.get_pending_outbox_local())["items"] if i["op_id"] == "op-comm-collide"][0]
            assert collide_row["status"] == "PENDING"

            # 2. Stale / missing cash form identity or version is rejected
            assert json.loads(
                phone_engine.correct_cash_local(12345.0, op_id="op-miss-ui-cash")
            )["success"] is False
            stale_cash_form = json.loads(
                phone_engine.correct_cash_local(
                    12345.0,
                    op_id="op-stale-ui-cash",
                    base_account_version=1,
                    expected_server_id=st_after_pull["desktop_server_id"],
                    expected_ledger_epoch=st_after_pull["desktop_ledger_epoch"],
                )
            )
            assert stale_cash_form["success"] is False
            wrong_epoch_cash = json.loads(
                phone_engine.correct_cash_local(
                    12345.0,
                    op_id="op-old-ep-cash",
                    base_account_version=st_after_pull["desktop_account_version"],
                    expected_server_id=st_after_pull["desktop_server_id"],
                    expected_ledger_epoch="old-epoch-xyz",
                )
            )
            assert wrong_epoch_cash["success"] is False

            # 3. Failed snapshot recovery on an ALREADY-paired device must reject bad server_id / Infinity units & keep protection
            bad_snap = {"server_id": snap["server_id"], "ledger_epoch": snap["ledger_epoch"]}  # missing snapshot_seq
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(bad_snap)))["success"] is False
            no_sid_snap = {**snap, "server_id": ""}
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(no_sid_snap)))["success"] is False
            inf_snap = {**snap, "holdings": [{**snap["holdings"][0], "units": "Infinity"}]}
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(inf_snap)))["success"] is False
            st_still_paired = json.loads(phone_engine.get_sync_state_local())
            assert st_still_paired["paired"] is True
            assert json.loads(phone_engine.update_holding_local("600900", 100, 25.0, False))["success"] is False

            # 4. Queue a PENDING fill + mark an INVALID item + a CONFLICT item; fresh same-epoch snapshot preserves ALL
            assert json.loads(phone_engine.execute_trade_local("000063", "BUY", 100, 30.0, market="a", op_id="op-keep-pend"))["queued"] is True
            assert json.loads(phone_engine.add_to_watchlist_local("000001", "平安银行", market="a", op_id="op-mark-inv"))["queued"] is True
            assert json.loads(phone_engine.add_to_watchlist_local("000002", "万科A", market="a", op_id="op-mark-conf"))["queued"] is True
            phone_engine.mark_outbox_push_results_local(json.dumps({
                "results": [
                    {"op_id": "op-mark-inv", "status": "INVALID", "error_code": "INVALID_PAYLOAD", "error_message": "bad"},
                    {"op_id": "op-mark-conf", "status": "CONFLICT", "error_code": "VERSION_CONFLICT", "error_message": "stale"},
                ]
            }))
            snap_same = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            snap_same["device_role"] = "mobile_sync"
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_same)))["success"] is True
            box_same = json.loads(phone_engine.get_pending_outbox_local())
            assert box_same["pending_count"] == 2
            assert box_same["invalid_count"] == 1
            assert box_same["conflict_count"] == 1

            # retry_outbox_op_local works on INVALID items too!
            assert json.loads(phone_engine.retry_outbox_op_local("op-mark-inv"))["requeued"] is True

            # 5. Auth revocation preserves unconfirmed outbox rows cleanly (quarantines PENDING -> CONFLICT)
            #    AND retry_outbox_op_local MUST refuse to re-arm while unpaired!
            clr_res = json.loads(phone_engine.clear_sync_metadata_local(False))
            assert clr_res["success"] is True and clr_res["paired"] is False
            box_revoked = json.loads(phone_engine.get_pending_outbox_local())
            assert box_revoked["conflict_count"] == 4
            assert any(i["error_code"] == "AUTH_REVOKED" for i in box_revoked["items"])
            unpaired_retry = json.loads(phone_engine.retry_outbox_op_local("op-keep-pend"))
            assert unpaired_retry["success"] is False and unpaired_retry["requeued"] is False

            # Blank-identity PENDING row must also be quarantined on snapshot install
            p_ledger = phone_engine._open_ledger()
            try:
                p_ledger.conn.execute(
                    """INSERT INTO mobile_outbox
                       (op_id, device_seq, op_type, base_account_version, server_id, ledger_epoch,
                        payload_json, request_hash, status, created_at, updated_at)
                       VALUES ('op-blank-id', 999, 'ADD_WATCHLIST', 1, '', '', '{}', 'h', 'PENDING', 't', 't')"""
                )
                p_ledger.conn.commit()
            finally:
                p_ledger.close()

            # Re-install snapshot with rotated epoch quarantines any PENDING row as CONFLICT(EPOCH_MISMATCH)
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap_same)))["success"] is True
            box_blank = json.loads(phone_engine.get_pending_outbox_local())
            blank_item = [i for i in box_blank["items"] if i["op_id"] == "op-blank-id"][0]
            assert blank_item["status"] == "CONFLICT" and blank_item["error_code"] == "EPOCH_MISMATCH"
            # Blank-identity row MUST NOT be retryable onto any desktop server
            blank_retry = json.loads(phone_engine.retry_outbox_op_local("op-blank-id"))
            assert blank_retry["success"] is False and blank_retry["requeued"] is False
            assert json.loads(phone_engine.retry_outbox_op_local("op-keep-pend"))["requeued"] is True
            rotated_snap = {**snap_same, "ledger_epoch": "rotated-epoch-999"}
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(rotated_snap)))["success"] is True
            box_rot = json.loads(phone_engine.get_pending_outbox_local())
            rot_item = [i for i in box_rot["items"] if i["op_id"] == "op-keep-pend"][0]
            assert rot_item["status"] == "CONFLICT" and rot_item["error_code"] == "EPOCH_MISMATCH"

            # New-epoch event reusing same op_id MUST NOT auto-ACK old-epoch conflict row
            fake_ack_delta = {
                "server_id": rotated_snap["server_id"],
                "ledger_epoch": rotated_snap["ledger_epoch"],
                "has_more": False,
                "events": [
                    {
                        "seq": int(rotated_snap["snapshot_seq"]) + 1,
                        "account": "real",
                        "event_type": "HOLDING_ADDED",
                        "entity_id": "000009",
                        "account_version": int(rotated_snap["account_version"]) + 1,
                        "op_id": "op-keep-pend",
                        "payload": {"symbol": "000009", "name": "中国宝安", "market": "a", "units": 0.0, "avg_cost": 0.0},
                    }
                ],
            }
            assert json.loads(phone_engine.apply_desktop_sync_events_local(json.dumps(fake_ack_delta)))["success"] is True
            box_after_collide = json.loads(phone_engine.get_pending_outbox_local())
            rot_still_conflict = [i for i in box_after_collide["items"] if i["op_id"] == "op-keep-pend"][0]
            assert rot_still_conflict["status"] == "CONFLICT" and rot_still_conflict["error_code"] == "EPOCH_MISMATCH"

            # Cross-server retry must be rejected
            other_srv_snap = {**snap_same, "server_id": "other-desktop-srv", "ledger_epoch": "other-epoch-1"}
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(other_srv_snap)))["success"] is True
            cross_srv_retry = json.loads(phone_engine.retry_outbox_op_local("op-keep-pend"))
            assert cross_srv_retry["success"] is False and cross_srv_retry["requeued"] is False

            # Explicit user unpair (purge_outbox=True) wipes outbox completely
            assert json.loads(phone_engine.clear_sync_metadata_local(True))["success"] is True
            box_purged = json.loads(phone_engine.get_pending_outbox_local())
            assert box_purged["pending_count"] == 0 and box_purged["conflict_count"] == 0 and box_purged["invalid_count"] == 0
    finally:
        phone_engine._DATA_DIR = orig_state[0]
        phone_engine._INITIALIZED = orig_state[1]


def test_phase1b_cross_epoch_no_false_ack_and_http_isolation(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    today_iso = date.today().isoformat()
    cfg = _cfg()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        sync_srv.set_sync_test_paths(ledger=ledger, config_path=cfg_path, alloc_state_path=tmp_path / "alloc.json")
        try:
            client = TestClient(sync_srv.app)
            sess = create_pairing_session(ledger, role="mobile_sync")
            pair = client.post(
                "/api/sync/pair",
                json={"pairing_code": sess["pairing_code"], "device_name": "Sync-Phone"},
            ).json()
            hdr = {"Authorization": f"Bearer {pair['device_token']}"}
            epoch_a = pair["ledger_epoch"]

            # 1. Duplicate CORRECT_CASH without base_account_version MUST still return INVALID_PAYLOAD
            cash_op = {
                "op_id": "op-cash-ver-req",
                "op_type": "CORRECT_CASH",
                "account": "real",
                "base_account_version": 1,
                "payload": {"cash_cny": 29000.0},
            }
            r_cash1 = client.post("/api/sync/push", headers=hdr, json={"ledger_epoch": epoch_a, "operations": [cash_op]})
            assert r_cash1.status_code == 200 and r_cash1.json()["results"][0]["status"] == "APPLIED"
            r_cash_nover = client.post(
                "/api/sync/push",
                headers=hdr,
                json={"ledger_epoch": epoch_a, "operations": [{k: v for k, v in cash_op.items() if k != "base_account_version"}]},
            )
            assert r_cash_nover.status_code == 200
            assert r_cash_nover.json()["results"][0]["status"] == "INVALID_PAYLOAD"

            # 2. HTTP per-op malformed isolation: zero version + non-dict + float version + list account + negative lot + valid op -> HTTP 200
            r_iso = client.post(
                "/api/sync/push",
                headers=hdr,
                json={
                    "ledger_epoch": epoch_a,
                    "operations": [
                        {"op_id": "op-zero-ver", "op_type": "CORRECT_CASH", "account": "real", "base_account_version": 0, "payload": {"cash_cny": 100.0}},
                        "not-a-dict",
                        {"op_id": "op-float-ver", "op_type": "CORRECT_CASH", "account": "real", "base_account_version": 1.75, "payload": {"cash_cny": 100.0}},
                        {"op_id": "op-list-acct", "op_type": "CORRECT_CASH", "account": [], "base_account_version": 2, "payload": {"cash_cny": 100.0}},
                        {"op_id": "op-neg-lot", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "600123", "min_lot_size": -1}},
                        {"op_id": "op-good-sib", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000005", "name": "世纪星源", "market": "a"}},
                    ],
                },
            )
            assert r_iso.status_code == 200
            assert [r["status"] for r in r_iso.json()["results"]] == [
                "INVALID_PAYLOAD",
                "INVALID_PAYLOAD",
                "INVALID_PAYLOAD",
                "INVALID_PAYLOAD",
                "INVALID_PAYLOAD",
                "APPLIED",
            ]

            # Oversized batch (>50) and blank epoch still return HTTP 422
            assert client.post("/api/sync/push", headers=hdr, json={"ledger_epoch": "", "operations": [cash_op]}).status_code == 422
            assert client.post("/api/sync/push", headers=hdr, json={"ledger_epoch": epoch_a, "operations": [cash_op] * 51}).status_code == 422

            # 3. Cross-epoch reset: epoch-A fill MUST NOT return ALREADY_APPLIED in epoch-B!
            fill_op = {
                "op_id": "op-epoch-fill",
                "op_type": "RECORD_MANUAL_FILL",
                "account": "real",
                "base_account_version": ledger.get_sync_handshake()["account_versions"]["real"],
                "payload": {
                    "symbol": "000063",
                    "market": "a",
                    "direction": "BUY",
                    "units": 100,
                    "price": 30.0,
                    "trade_date": today_iso,
                },
            }
            r_fa = client.post("/api/sync/push", headers=hdr, json={"ledger_epoch": epoch_a, "operations": [fill_op]})
            assert r_fa.status_code == 200 and r_fa.json()["results"][0]["status"] == "APPLIED"

            # Reset desktop ledger -> rotates to epoch_b and wipes trades/sync_operations
            ledger.initialize_from_monitor_config(cfg, reset=True)
            epoch_b = ledger.get_sync_handshake()["ledger_epoch"]
            assert epoch_b != epoch_a
            assert ledger.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0

            r_fb = client.post("/api/sync/push", headers=hdr, json={"ledger_epoch": epoch_b, "operations": [fill_op]})
            assert r_fb.status_code == 200 and r_fb.json()["results"][0]["status"] == "APPLIED"
            assert ledger.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        finally:
            sync_srv._SYNC_LEDGER = None


def test_phase1b_settlement_collision_migration_and_strict_contracts(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    android_py = Path(__file__).resolve().parents[1] / "app" / "openinvest-core" / "src" / "main" / "python_android"
    if str(android_py) not in sys.path:
        sys.path.insert(0, str(android_py))
    import phone_engine  # type: ignore

    today_iso = date.today().isoformat()
    cfg = _cfg()
    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg = desktop_dir / "market_monitor_config.json"
    desktop_cfg.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    phone_dir = tmp_path / "phone"
    phone_dir.mkdir()
    orig_state = (phone_engine._DATA_DIR, phone_engine._INITIALIZED)

    try:
        phone_engine.init_phone_env(str(phone_dir), "active_profit", "algorithm_only", "", "gemini-2.5-pro", "")
        with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
            d_ledger.initialize_from_monitor_config(cfg)
            # Create desktop real pending T+2 settlement (id=1, amount=1010)
            d_ledger.correct_cash(REAL_ACCOUNT, 30000.0, t2_pending=1010.0)
            snap = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            snap["device_role"] = "mobile_sync"
            assert len(snap["cash_settlements"]) == 1
            d_sid = snap["cash_settlements"][0]["id"]

            # Create mobile committee pending settlement, historical settled/cleared real settlements,
            # AND a committee trade colliding on desktop's PK ids!
            p_ledger = phone_engine._open_ledger()
            try:
                p_ledger.conn.execute(
                    """INSERT INTO cash_settlements
                       (id, account, symbol, amount_cny, trade_date, settle_date, source, status, created_at)
                       VALUES (?, 'committee', '09988', 550.0, ?, '2099-12-31', 'committee_test', 'pending', 't')""",
                    (d_sid, today_iso),
                )
                p_ledger.conn.execute(
                    """INSERT INTO cash_settlements
                       (id, account, symbol, amount_cny, trade_date, settle_date, source, status, created_at)
                       VALUES (99, 'real', '09988', 200.0, ?, '2020-01-01', 'hist_settled', 'settled', 't')""",
                    (today_iso,),
                )
                p_ledger.conn.execute(
                    """INSERT INTO trades
                       (id, ts, trade_date, account, symbol, direction, units, price, cash_delta, source, note)
                       VALUES (1, 't', ?, 'committee', '600519', 'BUY', 100, 1500.0, -150000.0, 'comm', 'keep')""",
                    (today_iso,),
                )
                p_ledger.conn.commit()
            finally:
                p_ledger.close()
            # Ensure desktop also has a trade with id=1 and a pending settlement with id=99 to test both PK collisions!
            d_ledger.apply_user_trade(
                symbol="000063", direction="BUY", units=100, price=30.0, trade_date=today_iso, note="d_trade_1"
            )
            snap = build_snapshot_payload(d_ledger, config_path=desktop_cfg, alloc_state_path=None)
            snap["device_role"] = "mobile_sync"
            snap["cash_settlements"].append({
                "id": 99, "symbol": "09988", "amount_cny": 120.0, "trade_date": today_iso, "settle_date": "2099-12-31", "source": "d_99"
            })

            # P0-F: Snapshot install preserves real pending (1010+120=1130), committee pending (550),
            # settled real row (200), AND committee trade id=1!
            assert json.loads(phone_engine.install_desktop_sync_snapshot_local(json.dumps(snap)))["success"] is True
            p_ledger = phone_engine._open_ledger()
            try:
                real_t2 = p_ledger._pending_cash(REAL_ACCOUNT)
                comm_t2 = p_ledger._pending_cash("committee")
                assert real_t2 == pytest.approx(1130.0)
                assert comm_t2 == pytest.approx(550.0)
                assert p_ledger.conn.execute(
                    "SELECT COUNT(*) FROM cash_settlements WHERE account = 'real' AND status = 'settled' AND amount_cny = 200.0"
                ).fetchone()[0] == 1
                assert p_ledger.conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE account = 'committee' AND id = 1"
                ).fetchone()[0] == 1
                assert p_ledger.conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE account = 'real' AND server_trade_id = 1"
                ).fetchone()[0] == 1

                # P0-E: Migrated blank-server PENDING row is quarantined immediately upon _ensure_mobile_outbox_table
                p_ledger.conn.execute(
                    """INSERT INTO mobile_outbox
                       (op_id, device_seq, op_type, base_account_version, server_id, ledger_epoch,
                        payload_json, request_hash, status, created_at, updated_at)
                       VALUES ('op-migrated-blank', 500, 'ADD_WATCHLIST', 1, '', ?, '{}', 'h', 'PENDING', 't', 't')""",
                    (snap["ledger_epoch"],),
                )
                p_ledger.conn.commit()
            finally:
                p_ledger.close()
            box_after_mig = json.loads(phone_engine.get_pending_outbox_local())
            mig_item = [i for i in box_after_mig["items"] if i["op_id"] == "op-migrated-blank"][0]
            assert mig_item["status"] == "CONFLICT" and mig_item["error_code"] == "EPOCH_MISMATCH"
            assert "server_id" in mig_item

            # P1-9: Snapshot rejects min_lot_size=0 and 1.75
            assert json.loads(
                phone_engine.install_desktop_sync_snapshot_local(
                    json.dumps({**snap, "holdings": [{**snap["holdings"][0], "min_lot_size": 0}]})
                )
            )["success"] is False
            assert json.loads(
                phone_engine.install_desktop_sync_snapshot_local(
                    json.dumps({**snap, "holdings": [{**snap["holdings"][0], "min_lot_size": 1.75}]})
                )
            )["success"] is False

            # P1-11: mark_outbox_push_results_local rejects mismatched epoch in expected args AND in response body,
            # and refuses to ACK CONFLICT rows
            bad_mark = json.loads(
                phone_engine.mark_outbox_push_results_local(
                    json.dumps({"results": [{"op_id": "op-migrated-blank", "status": "APPLIED"}]}),
                    expected_server_id=snap["server_id"],
                    expected_ledger_epoch="wrong-epoch",
                )
            )
            assert bad_mark["success"] is False
            bad_body_mark = json.loads(
                phone_engine.mark_outbox_push_results_local(
                    json.dumps({"server_id": "other-srv", "ledger_epoch": snap["ledger_epoch"], "results": [{"op_id": "op-migrated-blank", "status": "APPLIED"}]}),
                    expected_server_id=snap["server_id"],
                    expected_ledger_epoch=snap["ledger_epoch"],
                )
            )
            assert bad_body_mark["success"] is False
            same_ep_mark = json.loads(
                phone_engine.mark_outbox_push_results_local(
                    json.dumps({"results": [{"op_id": "op-migrated-blank", "status": "APPLIED"}]}),
                    expected_server_id=snap["server_id"],
                    expected_ledger_epoch=snap["ledger_epoch"],
                )
            )
            assert same_ep_mark["success"] is True and same_ep_mark["acked"] == 0

            # P2-4: Incremental TRADE_RECORDED preserves original trade note on mobile
            d_ledger.apply_user_trade(
                symbol="000063",
                direction="BUY",
                units=100,
                price=30.0,
                trade_date=today_iso,
                note="android_local_exec",
                op_id="op-note-preserve",
            )
            delta = build_pull_payload(d_ledger, since_seq=snap["snapshot_seq"], expected_epoch=snap["ledger_epoch"])
            assert json.loads(phone_engine.apply_desktop_sync_events_local(json.dumps(delta)))["success"] is True
            p_ledger = phone_engine._open_ledger()
            try:
                note_row = p_ledger.conn.execute(
                    "SELECT note FROM trades WHERE account = 'real' AND op_id = 'op-note-preserve'"
                ).fetchone()
                assert note_row is not None and note_row["note"] == "android_local_exec"
            finally:
                p_ledger.close()

            # Pull event reusing op_id of a CONFLICT row MUST NOT flip CONFLICT -> ACKED
            pull_clash = {
                "server_id": snap["server_id"],
                "ledger_epoch": snap["ledger_epoch"],
                "has_more": False,
                "events": [
                    {
                        "seq": int(snap["snapshot_seq"]) + 100,
                        "account": "real",
                        "event_type": "CASH_CORRECTED",
                        "entity_id": "real",
                        "account_version": int(snap["account_version"]) + 10,
                        "op_id": "op-migrated-blank",
                        "payload": {"cash_cny": 30000.0, "t2_pending_cash_cny": 1130.0},
                    }
                ],
            }
            assert json.loads(phone_engine.apply_desktop_sync_events_local(json.dumps(pull_clash)))["success"] is True
            box_clash = json.loads(phone_engine.get_pending_outbox_local())
            assert [i for i in box_clash["items"] if i["op_id"] == "op-migrated-blank"][0]["status"] == "CONFLICT"

            # P1-7: Reusing cash op_id with missing/mismatched identity is rejected
            cur_st = json.loads(phone_engine.get_sync_state_local())
            assert json.loads(
                phone_engine.correct_cash_local(
                    29000.0,
                    op_id="op-dup-cash-id",
                    base_account_version=cur_st["desktop_account_version"],
                    expected_server_id=cur_st["desktop_server_id"],
                    expected_ledger_epoch=cur_st["desktop_ledger_epoch"],
                )
            )["queued"] is True
            assert json.loads(
                phone_engine.correct_cash_local(29000.0, op_id="op-dup-cash-id")
            )["success"] is False

            # P1-7 standalone: stale paired cash form submitted after unpairing is rejected
            assert json.loads(phone_engine.clear_sync_metadata_local(True))["success"] is True
            assert json.loads(
                phone_engine.correct_cash_local(
                    11111.0,
                    expected_server_id=cur_st["desktop_server_id"],
                    expected_ledger_epoch=cur_st["desktop_ledger_epoch"],
                )
            )["success"] is False

            # P1-6 & P1-8: Desktop HTTP rejects account=null, lot 0/False/100.75 even on duplicate op_id,
            # and rejects blank-epoch legacy sync_operations wildcard!
            sync_srv.set_sync_test_paths(ledger=d_ledger, config_path=desktop_cfg, alloc_state_path=tmp_path / "alloc.json")
            try:
                client = TestClient(sync_srv.app)
                sess = create_pairing_session(d_ledger, role="mobile_sync")
                pair = client.post(
                    "/api/sync/pair",
                    json={"pairing_code": sess["pairing_code"], "device_name": "Strict-Phone"},
                ).json()
                hdr = {"Authorization": f"Bearer {pair['device_token']}"}
                ep = pair["ledger_epoch"]

                # Seed whitespace-only legacy op record -> must return CONFLICT / EPOCH_MISMATCH
                d_ledger.conn.execute(
                    """INSERT INTO sync_operations
                       (op_id, device_id, request_hash, status, result_json, processed_at, ledger_epoch)
                       VALUES ('op-legacy-blank-ep', 'old', 'h', 'APPLIED', '{}', 't', '   ')"""
                )
                d_ledger.conn.commit()
                r_wl_ok = client.post(
                    "/api/sync/push",
                    headers=hdr,
                    json={
                        "ledger_epoch": ep,
                        "operations": [
                            {"op_id": "op-dup-lot", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000010", "min_lot_size": 100}},
                        ],
                    },
                )
                assert r_wl_ok.status_code == 200 and r_wl_ok.json()["results"][0]["status"] == "APPLIED"
                r_strict = client.post(
                    "/api/sync/push",
                    headers=hdr,
                    json={
                        "ledger_epoch": ep,
                        "operations": [
                            {"op_id": "op-null-acct", "op_type": "CORRECT_CASH", "account": None, "base_account_version": 1, "payload": {"cash_cny": 100.0}},
                            {"op_id": "op-dup-lot", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000010", "min_lot_size": 0}},
                            {"op_id": "op-dup-lot", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000010", "min_lot_size": False}},
                            {"op_id": "op-dup-lot", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000010", "min_lot_size": 100.75}},
                            {"op_id": "op-legacy-blank-ep", "op_type": "ADD_WATCHLIST", "account": "real", "payload": {"symbol": "000011"}},
                        ],
                    },
                )
                assert r_strict.status_code == 200
                assert [r["status"] for r in r_strict.json()["results"]] == [
                    "INVALID_PAYLOAD",
                    "INVALID_PAYLOAD",
                    "INVALID_PAYLOAD",
                    "INVALID_PAYLOAD",
                    "CONFLICT",
                ]
                assert r_strict.json()["results"][4]["error_code"] == "EPOCH_MISMATCH"
            finally:
                sync_srv._SYNC_LEDGER = None
    finally:
        phone_engine._DATA_DIR = orig_state[0]
        phone_engine._INITIALIZED = orig_state[1]
