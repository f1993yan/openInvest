from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from urllib.parse import urlparse

from fastapi.testclient import TestClient

from db.account_ledger import AccountLedger
from services.sync_service import build_discovery_beacon, create_pairing_session


def _cfg() -> dict:
    return {
        "total_assets": 100000.0,
        "cash": 50000.0,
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
        "watchlist": [],
    }


def _is_private_or_tailscale(url: str) -> bool:
    parsed = urlparse(url)
    assert parsed.scheme in {"http", "https"}
    addr = ipaddress.ip_address(parsed.hostname or "")
    allowed_nets = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("100.64.0.0/10"),
    )
    return addr.version == 4 and any(addr in net for net in allowed_nets)


def test_phase3_endpoints_discovery_self_revoke_and_multipath_idempotency(tmp_path: Path) -> None:
    import backend.sync_server as sync_srv

    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    desktop_cfg = desktop_dir / "market_monitor_config.json"
    desktop_cfg.write_text(json.dumps(_cfg(), ensure_ascii=False), encoding="utf-8")

    # Isolated empty strategy files so test never touches live data/
    alloc = desktop_dir / "ashare_allocation_state.json"
    primary_factor = desktop_dir / "behavioral_factor_state.json"
    tracker = desktop_dir / "shadow_p7_ab_tracker.json"
    sh_alloc = desktop_dir / "shadow_p7_allocation_state.json"
    sh_factor = desktop_dir / "shadow_p7_behavioral_factor_state.json"
    sh_report = desktop_dir / "route_b_vs_p7_4week_report.json"
    for p in (alloc, primary_factor, tracker, sh_alloc, sh_factor, sh_report):
        p.write_text("{}", encoding="utf-8")

    orig_poll = sync_srv._STREAM_POLL_INTERVAL
    with AccountLedger(str(desktop_dir / "accounts.db")) as d_ledger:
        d_ledger.initialize_from_monitor_config(_cfg())
        sync_srv.set_sync_test_paths(
            ledger=d_ledger,
            config_path=desktop_cfg,
            alloc_state_path=alloc,
            primary_factor_path=primary_factor,
            shadow_tracker_path=tracker,
            shadow_alloc_path=sh_alloc,
            shadow_factor_path=sh_factor,
            shadow_report_path=sh_report,
        )
        sync_srv._STREAM_POLL_INTERVAL = 0.05
        try:
            client = TestClient(sync_srv.app)

            # 1. Auth required on all new Phase 3 endpoints
            assert client.get("/api/sync/endpoints").status_code == 401
            assert client.get("/api/sync/devices/self").status_code == 401
            assert client.post("/api/sync/devices/self/revoke").status_code == 401

            # Pair two separate mobile devices
            s1 = create_pairing_session(d_ledger, role="mobile_sync")
            p1 = client.post(
                "/api/sync/pair",
                json={"pairing_code": s1["pairing_code"], "device_name": "Phone-A"},
            ).json()
            h1 = {"Authorization": f"Bearer {p1['device_token']}"}

            s2 = create_pairing_session(d_ledger, role="mobile_readonly")
            p2 = client.post(
                "/api/sync/pair",
                json={"pairing_code": s2["pairing_code"], "device_name": "Phone-B"},
            ).json()
            h2 = {"Authorization": f"Bearer {p2['device_token']}"}

            # 2. Handshake and /api/sync/endpoints return strictly RFC1918 LAN or Tailscale CGNAT endpoints
            hs1 = client.get("/api/sync/handshake", headers=h1).json()
            assert "endpoints" in hs1 and isinstance(hs1["endpoints"], list)
            assert hs1["sync_port"] == sync_srv._SYNC_PORT
            for ep in hs1["endpoints"]:
                assert _is_private_or_tailscale(ep["url"])

            # Strict address boundary check: documentation/link-local/loopback/public MUST be rejected (P2-01)
            from unittest.mock import patch
            from services.sync_service import detect_local_endpoints

            with patch(
                "services.sync_service.socket.gethostbyname_ex",
                return_value=("host", [], ["192.0.2.1", "169.254.1.1", "127.0.0.1", "8.8.8.8", "192.168.10.20", "100.88.1.2"]),
            ), patch("services.sync_service.subprocess.run", side_effect=OSError("no tailscale")):
                with patch("services.sync_service.socket.socket") as mock_sock:
                    mock_sock.return_value.connect.side_effect = OSError("offline")
                    filtered = [e["url"] for e in detect_local_endpoints(port=8766)]
            assert "http://192.168.10.20:8766" in filtered
            assert "http://100.88.1.2:8766" in filtered
            for bad in ("192.0.2.1", "169.254.1.1", "127.0.0.1", "8.8.8.8"):
                assert all(bad not in u for u in filtered)

            ep_resp = client.get("/api/sync/endpoints", headers=h1)
            assert ep_resp.status_code == 200
            ep_data = ep_resp.json()
            assert ep_data["ok"] is True
            assert ep_data["server_id"] == hs1["server_id"]
            assert ep_data["mdns_service_type"] == "_openinvest-sync._tcp.local."
            for ep in ep_data["endpoints"]:
                assert _is_private_or_tailscale(ep["url"])

            # 3. Discovery beacon contains only non-sensitive identity metadata
            beacon = build_discovery_beacon(d_ledger, port=8766)
            assert set(beacon.keys()) == {"service", "protocol_version", "server_id", "port"}
            assert beacon["service"] == "openinvest-sync"
            assert beacon["server_id"] == hs1["server_id"]
            assert beacon["port"] == 8766

            # 4. /api/sync/devices/self exposes ONLY calling device (no token_hash, no other devices)
            self1 = client.get("/api/sync/devices/self", headers=h1).json()
            assert self1["ok"] is True
            assert self1["device_id"] == p1["device_id"]
            assert self1["device_name"] == "Phone-A"
            assert self1["role"] == "mobile_sync"
            assert self1["push_enabled"] is True
            assert "token_hash" not in self1
            assert p2["device_id"] not in json.dumps(self1)

            # 5. Multi-path reconnect idempotency: same op_id twice returns ALREADY_APPLIED without double-applying
            ver0 = int(hs1["account_versions"]["real"])
            op_payload = {
                "ledger_epoch": hs1["ledger_epoch"],
                "operations": [
                    {
                        "op_id": "op-multipath-idemp-001",
                        "device_seq": 1,
                        "op_type": "CORRECT_CASH",
                        "account": "real",
                        "base_account_version": ver0,
                        "payload": {"cash_cny": 52345.0, "t2_pending_cash_cny": 0.0, "note": "phase3"},
                    }
                ],
            }
            push1 = client.post("/api/sync/push", headers=h1, json=op_payload)
            assert push1.status_code == 200
            r1 = push1.json()["results"][0]
            assert r1["status"] == "APPLIED"

            # Reconnect / retry same op_id on another path
            push2 = client.post("/api/sync/push", headers=h1, json=op_payload)
            assert push2.status_code == 200
            r2 = push2.json()["results"][0]
            assert r2["status"] == "ALREADY_APPLIED"
            assert d_ledger.account_summary("real")["cash_cny"] == 52345.0

            # Strategy mirror hash stays consistent across reconnects
            hs_after = client.get("/api/sync/handshake", headers=h1).json()
            assert hs_after["strategy_mirror_hash"] == hs1["strategy_mirror_hash"]

            # 6. Self-revoke revokes ONLY caller; WS delivers auth_revoked; Phone-B stays active
            with client.websocket_connect("/api/sync/stream", headers=h1) as ws1:
                conn1 = ws1.receive_json()
                assert conn1["type"] == "connected"
                rev_resp = client.post("/api/sync/devices/self/revoke", headers=h1)
                assert rev_resp.status_code == 200
                assert rev_resp.json()["revoked"] is True
                assert rev_resp.json()["device_id"] == p1["device_id"]
                rev_msg = ws1.receive_json()
                assert rev_msg["type"] == "auth_revoked"

            assert client.get("/api/sync/handshake", headers=h1).status_code in (401, 403)
            # Phone-B remains unaffected
            self2 = client.get("/api/sync/devices/self", headers=h2)
            assert self2.status_code == 200
            assert self2.json()["device_id"] == p2["device_id"]
            assert self2.json()["status"] == "active"
        finally:
            sync_srv._STREAM_POLL_INTERVAL = orig_poll
            sync_srv._SYNC_LEDGER = None
