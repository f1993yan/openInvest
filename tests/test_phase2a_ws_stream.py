from __future__ import annotations

from datetime import date
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from db.account_ledger import AccountLedger, REAL_ACCOUNT
from services.sync_service import create_pairing_session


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
            }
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


def _receive_type(ws, target_type: str, max_frames: int = 8) -> dict:
    for _ in range(max_frames):
        msg = ws.receive_json()
        if msg.get("type") == target_type:
            return msg
    raise AssertionError(f"Did not receive frame type={target_type!r} within {max_frames} frames")


def test_phase2a_ws_auth_rejects_missing_bad_query_and_revoked(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    cfg = _cfg()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        sync_srv.set_sync_test_paths(ledger=ledger, config_path=cfg_path, alloc_state_path=tmp_path / "alloc.json")
        orig_poll = sync_srv._STREAM_POLL_INTERVAL
        sync_srv._STREAM_POLL_INTERVAL = 0.05
        try:
            client = TestClient(sync_srv.app)
            sess = create_pairing_session(ledger, role="mobile_sync")
            pair = client.post(
                "/api/sync/pair",
                json={"pairing_code": sess["pairing_code"], "device_name": "WS-Phone"},
            ).json()
            tok = pair["device_token"]

            # 1. Missing Authorization header -> close 4401
            with pytest.raises(WebSocketDisconnect) as exc1:
                with client.websocket_connect("/api/sync/stream"):
                    pass
            assert exc1.value.code == 4401

            # 2. Invalid bearer token -> close 4401
            with pytest.raises(WebSocketDisconnect) as exc2:
                with client.websocket_connect("/api/sync/stream", headers={"Authorization": "Bearer bad-token"}):
                    pass
            assert exc2.value.code == 4401

            # 3. Query-string token without Authorization header -> rejected 4401
            with pytest.raises(WebSocketDisconnect) as exc3:
                with client.websocket_connect(f"/api/sync/stream?token={tok}"):
                    pass
            assert exc3.value.code == 4401

            # 4. Revoked device -> close 4403
            assert ledger.revoke_device(pair["device_id"]) is True
            with pytest.raises(WebSocketDisconnect) as exc4:
                with client.websocket_connect("/api/sync/stream", headers={"Authorization": f"Bearer {tok}"}):
                    pass
            assert exc4.value.code == 4403
        finally:
            sync_srv._STREAM_POLL_INTERVAL = orig_poll
            sync_srv._SYNC_LEDGER = None


def test_phase2a_ws_stream_hints_push_epoch_role_and_live_revoke(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    today_iso = date.today().isoformat()
    cfg = _cfg()
    cfg_path = tmp_path / "market_monitor_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    with AccountLedger(str(tmp_path / "accounts.db")) as ledger:
        ledger.initialize_from_monitor_config(cfg)
        sync_srv.set_sync_test_paths(ledger=ledger, config_path=cfg_path, alloc_state_path=tmp_path / "alloc.json")
        orig_poll = sync_srv._STREAM_POLL_INTERVAL
        sync_srv._STREAM_POLL_INTERVAL = 0.05
        try:
            client = TestClient(sync_srv.app)
            sess = create_pairing_session(ledger, role="mobile_sync")
            pair = client.post(
                "/api/sync/pair",
                json={"pairing_code": sess["pairing_code"], "device_name": "WS-Sync-Phone"},
            ).json()
            hdr = {"Authorization": f"Bearer {pair['device_token']}"}
            epoch_a = pair["ledger_epoch"]

            with client.websocket_connect("/api/sync/stream", headers=hdr) as ws:
                # 1. Connected handshake frame
                conn_msg = ws.receive_json()
                assert conn_msg["type"] == "connected"
                assert conn_msg["server_id"] == pair["server_id"]
                assert conn_msg["ledger_epoch"] == epoch_a
                assert conn_msg["device_role"] == "mobile_sync"
                assert conn_msg["push_enabled"] is True
                seq0 = int(conn_msg["latest_seq"])

                # 2. Ping -> Pong
                ws.send_json({"type": "ping"})
                pong = _receive_type(ws, "pong")
                assert pong["type"] == "pong"

                # 3. Desktop trade triggers real-time sync_hint
                ledger.apply_user_trade(
                    symbol="000063",
                    direction="BUY",
                    units=100,
                    price=30.0,
                    trade_date=today_iso,
                )
                hint1 = _receive_type(ws, "sync_hint")
                assert hint1["latest_seq"] > seq0
                assert hint1["ledger_epoch"] == epoch_a
                assert hint1["account_versions"]["real"] >= 2
                seq1 = int(hint1["latest_seq"])

                # 4. Immediate notify_now() wake-up test: use a LONG poll interval (10s) and verify push arrives < 1.5s!
                sync_srv._STREAM_POLL_INTERVAL = 10.0
                push_started = __import__("time").monotonic()
                push_resp = client.post(
                    "/api/sync/push",
                    headers=hdr,
                    json={
                        "ledger_epoch": epoch_a,
                        "operations": [
                            {
                                "op_id": "op-ws-push-wl",
                                "op_type": "ADD_WATCHLIST",
                                "account": "real",
                                "payload": {"symbol": "000001", "name": "平安银行", "market": "a"},
                            }
                        ],
                    },
                )
                assert push_resp.status_code == 200
                assert push_resp.json()["results"][0]["status"] == "APPLIED"
                hint2 = _receive_type(ws, "sync_hint")
                assert (__import__("time").monotonic() - push_started) < 2.0
                assert hint2["latest_seq"] > seq1
                sync_srv._STREAM_POLL_INTERVAL = 0.05

                # 4b. Independent SQLite connection (simulating separate desktop process) triggers sync_hint
                with AccountLedger(str(tmp_path / "accounts.db")) as other_proc_ledger:
                    other_proc_ledger.correct_cash(REAL_ACCOUNT, 28500.0)
                hint_ext = _receive_type(ws, "sync_hint")
                assert hint_ext["latest_seq"] > hint2["latest_seq"]

                # 5. Ledger epoch reset emits sync_hint with rotated epoch
                ledger.initialize_from_monitor_config(cfg, reset=True)
                epoch_b = ledger.get_sync_handshake()["ledger_epoch"]
                assert epoch_b != epoch_a
                hint_ep = _receive_type(ws, "sync_hint")
                assert hint_ep["ledger_epoch"] == epoch_b

                # 6. Role downgrade emits role_changed with push_enabled=False
                assert ledger.set_device_role(pair["device_id"], "mobile_readonly") is True
                role_msg = _receive_type(ws, "role_changed")
                assert role_msg["device_role"] == "mobile_readonly"
                assert role_msg["push_enabled"] is False

                # 7. Live device revocation sends auth_revoked and closes socket with 4403
                assert ledger.revoke_device(pair["device_id"]) is True
                rev_msg = _receive_type(ws, "auth_revoked")
                assert rev_msg["reason"] == "DEVICE_REVOKED"
                with pytest.raises(WebSocketDisconnect) as exc_close:
                    ws.receive_json()
                assert exc_close.value.code == 4403
        finally:
            sync_srv._STREAM_POLL_INTERVAL = orig_poll
            sync_srv._SYNC_LEDGER = None
