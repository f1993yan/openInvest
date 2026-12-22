"""Desktop-authoritative account synchronization helpers & pairing CLI.

Phase 0 + Phase 1A:
- Desktop ``db/accounts.db`` is the single source of truth.
- Generates short-lived single-use pairing codes and LAN/Tailscale endpoint hints.
- Builds consistent read-only handshake, baseline snapshot, and incremental pull payloads.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from db.account_ledger import REAL_ACCOUNT, AccountLedger

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "jobs" / "market_monitor_config.json"
DEFAULT_ALLOC_STATE_PATH = ROOT / "data" / "ashare_allocation_state.json"
DEFAULT_PRIMARY_FACTOR_PATH = ROOT / "data" / "behavioral_factor_state.json"
DEFAULT_SHADOW_TRACKER_PATH = ROOT / "data" / "shadow_p7_ab_tracker.json"
DEFAULT_SHADOW_ALLOC_PATH = ROOT / "data" / "shadow_p7_allocation_state.json"
DEFAULT_SHADOW_FACTOR_PATH = ROOT / "data" / "shadow_p7_behavioral_factor_state.json"
DEFAULT_SHADOW_REPORT_PATH = ROOT / "data" / "route_b_vs_p7_4week_report.json"
DEFAULT_SYNC_PORT = int(os.getenv("OPENINVEST_SYNC_PORT", "8766") or 8766)


class StrategyMirrorReadError(RuntimeError):
    """Raised when an existing desktop strategy JSON file cannot be read or parsed."""


def _read_json_safe(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_strategy_json_strict(path: Optional[Path]) -> Dict[str, Any]:
    """Read strategy JSON strictly: FileNotFoundError -> {}, any other error -> raise."""
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise StrategyMirrorReadError(f"策略文件读取失败 ({path.name}): {exc}") from exc
    if not isinstance(data, dict):
        raise StrategyMirrorReadError(f"策略文件根节点必须为对象 ({path.name})")
    return data


def detect_local_endpoints(port: int = DEFAULT_SYNC_PORT) -> List[Dict[str, str]]:
    """Detect local LAN IPv4 and optional Tailscale (100.64.0.0/10) addresses."""
    lan_ips: List[str] = []
    tailscale_ips: List[str] = []
    candidates: List[str] = []

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            candidates.append(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass

    try:
        hostname_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        candidates.extend(hostname_ips)
    except OSError:
        pass

    # Optional Tailscale CLI check when installed on Windows/Linux
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                ip_txt = line.strip()
                if ip_txt:
                    candidates.append(ip_txt)
    except Exception:
        pass

    seen: set[str] = set()
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    rfc1918_nets = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    for raw in candidates:
        ip_txt = str(raw or "").strip()
        if not ip_txt or ip_txt in seen or ip_txt.startswith("127."):
            continue
        try:
            addr = ipaddress.ip_address(ip_txt)
        except ValueError:
            continue
        if addr.version != 4 or addr.is_loopback or addr.is_link_local:
            continue
        seen.add(ip_txt)
        if addr in cgnat:
            tailscale_ips.append(ip_txt)
        elif any(addr in net for net in rfc1918_nets):
            lan_ips.append(ip_txt)

    endpoints: List[Dict[str, str]] = []
    for ip_txt in lan_ips:
        endpoints.append({"kind": "lan", "url": f"http://{ip_txt}:{port}"})
    for ip_txt in tailscale_ips:
        endpoints.append({"kind": "tailscale", "url": f"http://{ip_txt}:{port}"})
    return endpoints


def create_pairing_session(
    ledger: AccountLedger,
    *,
    port: int = DEFAULT_SYNC_PORT,
    ttl_seconds: int = 300,
    role: str = "mobile_sync",
) -> Dict[str, Any]:
    """Generate a single-use pairing code and endpoint payload for QR/manual binding."""
    info = ledger.create_pairing_code(ttl_seconds=ttl_seconds, role=role)
    endpoints = detect_local_endpoints(port=port)
    primary = next((e["url"] for e in endpoints if e["kind"] == "lan"), "")
    backup = next((e["url"] for e in endpoints if e["kind"] == "tailscale"), "")
    qr_payload = json.dumps(
        {
            "protocol_version": 1,
            "server_id": info["server_id"],
            "ledger_epoch": info["ledger_epoch"],
            "pairing_code": info["pairing_code"],
            "expires_at": info["expires_at"],
            "primary_url": primary,
            "backup_url": backup,
            "endpoints": endpoints,
        },
        ensure_ascii=False,
    )
    return {
        **info,
        "primary_url": primary,
        "backup_url": backup,
        "endpoints": endpoints,
        "qr_payload": qr_payload,
    }


def _strategy_metadata(
    config_path: Optional[Path] = DEFAULT_CONFIG_PATH,
    alloc_state_path: Optional[Path] = DEFAULT_ALLOC_STATE_PATH,
    alloc_raw_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = _read_json_safe(config_path)
    alloc_raw = alloc_raw_override if alloc_raw_override is not None else _read_json_safe(alloc_state_path)
    real_plan = (alloc_raw.get("accounts") or {}).get(REAL_ACCOUNT) or {}
    from jobs.trading_mode import DEFAULT_TRADING_MODE, normalize_trading_mode

    mode = normalize_trading_mode(cfg.get("trading_mode", DEFAULT_TRADING_MODE))
    try:
        from services.ashare_allocation import active_factor_model_key, active_model_key, shadow_model_key

        alloc_model = active_model_key(cfg)
        factor_model = active_factor_model_key(cfg)
        shadow_model = shadow_model_key(cfg)
    except Exception:
        alloc_model = str(cfg.get("ashare_allocation_model") or "ashare_e30_cv_iv_v1")
        factor_model = "ashare_e30_v1" if alloc_model == "ashare_e30_cv_iv_v1" else "a_share_behavioral_v1"
        shadow_model = str(cfg.get("ashare_shadow_model") or "ashare_transaction_cost_regularized_v1")

    return {
        "engine_version": "route_b_sync_2b",
        "trading_mode": mode,
        "total_assets": float(cfg.get("total_assets") or 0.0),
        "allocation_model": alloc_model,
        "factor_model": factor_model,
        "shadow_model": shadow_model,
        "membership_policy": str(real_plan.get("membership_policy") or ""),
        "plan_revision": str(real_plan.get("revision") or ""),
    }


def _real_only_alloc_state(alloc_raw: Dict[str, Any]) -> Dict[str, Any]:
    """Extract real-account weekly plan only so committee internals stay private to desktop."""
    if not alloc_raw:
        return {}
    accounts = alloc_raw.get("accounts")
    if isinstance(accounts, dict):
        real_plan = accounts.get(REAL_ACCOUNT)
        if isinstance(real_plan, dict) and real_plan:
            return {
                "version": int(alloc_raw.get("version") or 1),
                "accounts": {REAL_ACCOUNT: real_plan},
            }
        return {}
    return {}


def build_strategy_mirror_payload(
    ledger: AccountLedger,
    *,
    config_path: Optional[Path] = DEFAULT_CONFIG_PATH,
    alloc_state_path: Optional[Path] = DEFAULT_ALLOC_STATE_PATH,
    primary_factor_path: Optional[Path] = DEFAULT_PRIMARY_FACTOR_PATH,
    shadow_tracker_path: Optional[Path] = DEFAULT_SHADOW_TRACKER_PATH,
    shadow_alloc_path: Optional[Path] = DEFAULT_SHADOW_ALLOC_PATH,
    shadow_factor_path: Optional[Path] = DEFAULT_SHADOW_FACTOR_PATH,
    shadow_report_path: Optional[Path] = DEFAULT_SHADOW_REPORT_PATH,
) -> Dict[str, Any]:
    """Build deterministic read-only mirror of Route B weekly plan, factors, and Shadow P7 state."""
    hs = ledger.get_sync_handshake()
    alloc_raw = _read_strategy_json_strict(alloc_state_path)
    primary_factor = _read_strategy_json_strict(primary_factor_path)
    shadow_tracker = _read_strategy_json_strict(shadow_tracker_path)
    shadow_alloc = _read_strategy_json_strict(shadow_alloc_path)
    shadow_factor = _read_strategy_json_strict(shadow_factor_path)
    shadow_report = _read_strategy_json_strict(shadow_report_path)
    strategy_meta = _strategy_metadata(
        config_path=config_path,
        alloc_state_path=alloc_state_path,
        alloc_raw_override=alloc_raw,
    )
    alloc_real = _real_only_alloc_state(alloc_raw)

    canonical_bundle = {
        "strategy_meta": strategy_meta,
        "ashare_allocation_state": alloc_real,
        "behavioral_factor_state": primary_factor,
        "shadow_p7_ab_tracker": shadow_tracker,
        "shadow_p7_allocation_state": shadow_alloc,
        "shadow_p7_behavioral_factor_state": shadow_factor,
        "route_b_vs_p7_report": shadow_report,
    }
    mirror_hash = hashlib.sha256(
        json.dumps(canonical_bundle, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "server_id": str(hs.get("server_id") or ""),
        "ledger_epoch": str(hs.get("ledger_epoch") or ""),
        "mirror_hash": mirror_hash,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **canonical_bundle,
    }


def build_discovery_beacon(
    ledger: AccountLedger,
    *,
    port: int = DEFAULT_SYNC_PORT,
) -> Dict[str, Any]:
    """Minimal non-sensitive LAN/mDNS beacon payload (no tokens, secrets, or ledger data)."""
    hs = ledger.get_sync_handshake()
    return {
        "service": "openinvest-sync",
        "protocol_version": 1,
        "server_id": str(hs.get("server_id") or ""),
        "port": int(port),
    }


def build_handshake_payload(
    ledger: AccountLedger,
    *,
    config_path: Optional[Path] = DEFAULT_CONFIG_PATH,
    alloc_state_path: Optional[Path] = DEFAULT_ALLOC_STATE_PATH,
    primary_factor_path: Optional[Path] = DEFAULT_PRIMARY_FACTOR_PATH,
    shadow_tracker_path: Optional[Path] = DEFAULT_SHADOW_TRACKER_PATH,
    shadow_alloc_path: Optional[Path] = DEFAULT_SHADOW_ALLOC_PATH,
    shadow_factor_path: Optional[Path] = DEFAULT_SHADOW_FACTOR_PATH,
    shadow_report_path: Optional[Path] = DEFAULT_SHADOW_REPORT_PATH,
    sync_port: int = DEFAULT_SYNC_PORT,
) -> Dict[str, Any]:
    base = ledger.get_sync_handshake()
    try:
        mirror = build_strategy_mirror_payload(
            ledger,
            config_path=config_path,
            alloc_state_path=alloc_state_path,
            primary_factor_path=primary_factor_path,
            shadow_tracker_path=shadow_tracker_path,
            shadow_alloc_path=shadow_alloc_path,
            shadow_factor_path=shadow_factor_path,
            shadow_report_path=shadow_report_path,
        )
        base.update(mirror["strategy_meta"])
        base["strategy_mirror_hash"] = mirror["mirror_hash"]
        base["strategy_plan_revision"] = str(mirror["strategy_meta"].get("plan_revision") or "")
        base["strategy_mirror_unavailable"] = False
    except StrategyMirrorReadError as exc:
        meta = _strategy_metadata(config_path=config_path, alloc_state_path=alloc_state_path)
        base.update(meta)
        base["strategy_mirror_hash"] = ""
        base["strategy_plan_revision"] = str(meta.get("plan_revision") or "")
        base["strategy_mirror_unavailable"] = True
        base["strategy_mirror_error"] = str(exc)
    base["sync_port"] = int(sync_port)
    base["endpoints"] = detect_local_endpoints(port=int(sync_port))
    return base


def build_snapshot_payload(
    ledger: AccountLedger,
    *,
    account: str = REAL_ACCOUNT,
    trades_limit: int = 200,
    config_path: Optional[Path] = DEFAULT_CONFIG_PATH,
    alloc_state_path: Optional[Path] = DEFAULT_ALLOC_STATE_PATH,
) -> Dict[str, Any]:
    snap = ledger.get_sync_snapshot(account=account, trades_limit=trades_limit)
    meta = _strategy_metadata(config_path=config_path, alloc_state_path=alloc_state_path)
    snap["config_meta"] = meta
    return snap


def build_pull_payload(
    ledger: AccountLedger,
    *,
    since_seq: int = 0,
    expected_epoch: Optional[str] = None,
    limit: int = 500,
) -> Dict[str, Any]:
    return ledger.get_sync_events(
        since_seq=since_seq,
        limit=limit,
        expected_epoch=expected_epoch,
    )


def process_push_payload(
    ledger: AccountLedger,
    *,
    device_id: str,
    ledger_epoch: Optional[str],
    operations: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return ledger.apply_sync_push_batch(
        device_id=device_id,
        ledger_epoch=ledger_epoch,
        operations=operations,
    )


def _main() -> None:
    parser = argparse.ArgumentParser(description="OpenInvest Desktop Sync Pairing & Device CLI")
    parser.add_argument("--create-pair", action="store_true", help="Create a single-use pairing code")
    parser.add_argument("--role", type=str, default="mobile_sync", choices=["mobile_sync", "mobile_readonly"], help="Pairing role")
    parser.add_argument("--port", type=int, default=DEFAULT_SYNC_PORT, help="Sync server port")
    parser.add_argument("--ttl", type=int, default=300, help="Pairing code TTL seconds")
    parser.add_argument("--list-devices", action="store_true", help="List paired mobile devices")
    parser.add_argument("--revoke", type=str, default="", help="Revoke device by device_id")
    parser.add_argument("--set-role", nargs=2, metavar=("DEVICE_ID", "ROLE"), help="Update role of paired device")
    args = parser.parse_args()

    with AccountLedger() as ledger:
        if args.create_pair:
            res = create_pairing_session(ledger, port=args.port, ttl_seconds=args.ttl, role=args.role)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if args.revoke:
            ok = ledger.revoke_device(args.revoke.strip())
            print(json.dumps({"revoked": ok, "device_id": args.revoke.strip()}, ensure_ascii=False))
            return
        if args.set_role:
            dev_id, new_role = args.set_role[0].strip(), args.set_role[1].strip()
            ok = ledger.set_device_role(dev_id, new_role)
            print(json.dumps({"updated": ok, "device_id": dev_id, "role": new_role}, ensure_ascii=False))
            return
        if args.list_devices:
            print(json.dumps({"devices": ledger.list_devices()}, ensure_ascii=False, indent=2))
            return
        print(json.dumps(build_handshake_payload(ledger), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
