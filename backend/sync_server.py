"""Dedicated minimal FastAPI sync server for desktop <-> Android LAN/Tailscale sync.

Only exposes:
- GET /api/health
- POST /api/sync/pair (single-use pairing code)
- GET /api/sync/handshake (per-device bearer token required)
- GET /api/sync/snapshot (per-device bearer token required)
- GET /api/sync/pull (per-device bearer token required)
- POST /api/sync/push (per-device bearer token + writable role required)
- WS /api/sync/stream (independent bearer header auth before accept)

Does NOT expose admin/ledger-replace routes or run heavy LLM committee pipelines.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Optional, Set

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from db.account_ledger import AccountLedger
from services.sync_service import (
    DEFAULT_ALLOC_STATE_PATH,
    DEFAULT_CONFIG_PATH,
    DEFAULT_PRIMARY_FACTOR_PATH,
    DEFAULT_SHADOW_ALLOC_PATH,
    DEFAULT_SHADOW_FACTOR_PATH,
    DEFAULT_SHADOW_REPORT_PATH,
    DEFAULT_SHADOW_TRACKER_PATH,
    DEFAULT_SYNC_PORT,
    StrategyMirrorReadError,
    build_discovery_beacon,
    build_handshake_payload,
    build_pull_payload,
    build_snapshot_payload,
    build_strategy_mirror_payload,
    detect_local_endpoints,
    process_push_payload,
)

MDNS_SERVICE_TYPE = "_openinvest-sync._tcp.local."

_SYNC_LEDGER: Optional[AccountLedger] = None
_SYNC_PORT: int = DEFAULT_SYNC_PORT
_SYNC_CONFIG_PATH: Path = DEFAULT_CONFIG_PATH
_SYNC_ALLOC_STATE_PATH: Path = DEFAULT_ALLOC_STATE_PATH
_SYNC_PRIMARY_FACTOR_PATH: Path = DEFAULT_PRIMARY_FACTOR_PATH
_SYNC_SHADOW_TRACKER_PATH: Path = DEFAULT_SHADOW_TRACKER_PATH
_SYNC_SHADOW_ALLOC_PATH: Path = DEFAULT_SHADOW_ALLOC_PATH
_SYNC_SHADOW_FACTOR_PATH: Path = DEFAULT_SHADOW_FACTOR_PATH
_SYNC_SHADOW_REPORT_PATH: Path = DEFAULT_SHADOW_REPORT_PATH
_STREAM_POLL_INTERVAL: float = float(os.getenv("OPENINVEST_SYNC_WS_POLL_SEC", "0.4"))
_STREAM_HEARTBEAT_SEC: float = float(os.getenv("OPENINVEST_SYNC_WS_HEARTBEAT_SEC", "25.0"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(eq=False)
class _StreamClient:
    websocket: WebSocket
    device_id: str
    role: str
    last_seq: int
    last_epoch: str
    last_strategy_hash: str = ""
    last_sent_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json_safe(self, payload: Dict[str, Any]) -> bool:
        try:
            async with self.lock:
                await self.websocket.send_json(payload)
            self.last_sent_at = time.monotonic()
            return True
        except Exception:
            return False


class SyncStreamHub:
    """Broadcasts lightweight ledger change hints to authenticated WebSocket clients."""

    def __init__(self) -> None:
        self._clients: Set[_StreamClient] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._stopping = False

    def _sync_for_current_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._lock = asyncio.Lock()
            self._wake_event = asyncio.Event()
            self._clients.clear()
            self._poll_task = None
            self._stopping = False
        assert self._lock is not None
        return self._lock

    def _ensure_wake_event(self) -> asyncio.Event:
        self._sync_for_current_loop()
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        return self._wake_event

    def notify_now(self) -> None:
        wake = self._wake_event
        loop = self._loop
        if wake is None or loop is None or loop.is_closed():
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            wake.set()
        else:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    async def register(self, client: _StreamClient) -> None:
        lock = self._sync_for_current_loop()
        async with lock:
            self._stopping = False
            self._clients.add(client)
            self._ensure_wake_event()
            if self._poll_task is None or self._poll_task.done():
                self._poll_task = asyncio.create_task(self._poll_loop())

    async def unregister(self, client: _StreamClient) -> None:
        lock = self._sync_for_current_loop()
        async with lock:
            self._clients.discard(client)
            if not self._clients and self._poll_task is not None and not self._poll_task.done():
                self._poll_task.cancel()
                self._poll_task = None

    async def shutdown(self) -> None:
        lock = self._sync_for_current_loop()
        async with lock:
            self._stopping = True
            clients = list(self._clients)
            self._clients.clear()
            task = self._poll_task
            self._poll_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for client in clients:
            try:
                await client.websocket.close(code=1001, reason="SERVER_SHUTDOWN")
            except Exception:
                pass

    def _read_snapshot_and_devices(self, device_ids: Set[str]) -> tuple[Dict[str, Any], Dict[str, Optional[Dict[str, Any]]]]:
        ledger = get_sync_ledger()
        hs = build_handshake_payload(
            ledger,
            config_path=_SYNC_CONFIG_PATH,
            alloc_state_path=_SYNC_ALLOC_STATE_PATH,
            primary_factor_path=_SYNC_PRIMARY_FACTOR_PATH,
            shadow_tracker_path=_SYNC_SHADOW_TRACKER_PATH,
            shadow_alloc_path=_SYNC_SHADOW_ALLOC_PATH,
            shadow_factor_path=_SYNC_SHADOW_FACTOR_PATH,
            shadow_report_path=_SYNC_SHADOW_REPORT_PATH,
        )
        dev_states = {did: ledger.get_device_state(did) for did in device_ids}
        return hs, dev_states

    async def _poll_loop(self) -> None:
        wake = self._ensure_wake_event()
        while not self._stopping:
            lock = self._sync_for_current_loop()
            async with lock:
                snapshot_clients = list(self._clients)
            if not snapshot_clients:
                return
            wake.clear()
            try:
                dev_ids = {c.device_id for c in snapshot_clients}
                hs, dev_states = await asyncio.to_thread(self._read_snapshot_and_devices, dev_ids)
                cur_seq = int(hs.get("latest_seq") or 0)
                cur_epoch = str(hs.get("ledger_epoch") or "")
                cur_server_id = str(hs.get("server_id") or "")
                cur_strategy_hash = str(hs.get("strategy_mirror_hash") or "")
                acct_versions = hs.get("account_versions") or {}
                now_mono = time.monotonic()
                now_iso = _utc_now_iso()
                dead: list[_StreamClient] = []

                for client in snapshot_clients:
                    st = dev_states.get(client.device_id)
                    if st is None or st.get("status") != "active":
                        await client.send_json_safe(
                            {"type": "auth_revoked", "reason": "DEVICE_REVOKED", "server_time": now_iso}
                        )
                        try:
                            await client.websocket.close(code=4403, reason="DEVICE_REVOKED")
                        except Exception:
                            pass
                        dead.append(client)
                        continue

                    new_role = str(st.get("role") or "mobile_readonly")
                    if new_role != client.role:
                        client.role = new_role
                        ok = await client.send_json_safe(
                            {
                                "type": "role_changed",
                                "device_role": new_role,
                                "push_enabled": new_role in {"mobile_sync", "mobile_rw"},
                                "server_time": now_iso,
                            }
                        )
                        if not ok:
                            dead.append(client)
                            continue

                    if (
                        cur_seq > client.last_seq
                        or cur_epoch != client.last_epoch
                        or (cur_strategy_hash and cur_strategy_hash != client.last_strategy_hash)
                    ):
                        ok = await client.send_json_safe(
                            {
                                "type": "sync_hint",
                                "server_id": cur_server_id,
                                "ledger_epoch": cur_epoch,
                                "latest_seq": cur_seq,
                                "strategy_mirror_hash": cur_strategy_hash,
                                "account_versions": acct_versions,
                                "server_time": now_iso,
                            }
                        )
                        if not ok:
                            dead.append(client)
                            continue
                        client.last_seq = cur_seq
                        client.last_epoch = cur_epoch
                        client.last_strategy_hash = cur_strategy_hash
                    elif now_mono - client.last_sent_at >= _STREAM_HEARTBEAT_SEC:
                        ok = await client.send_json_safe(
                            {"type": "heartbeat", "server_time": now_iso}
                        )
                        if not ok:
                            dead.append(client)

                if dead:
                    lock = self._sync_for_current_loop()
                    async with lock:
                        for c in dead:
                            self._clients.discard(c)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep watcher alive across transient SQLite busy errors
                pass

            try:
                await asyncio.wait_for(wake.wait(), timeout=max(0.05, _STREAM_POLL_INTERVAL))
            except asyncio.TimeoutError:
                pass


stream_hub = SyncStreamHub()


def get_sync_ledger() -> AccountLedger:
    global _SYNC_LEDGER
    import sys

    if _SYNC_LEDGER is not None:
        return _SYNC_LEDGER
    srv_mod = sys.modules.get("backend.server")
    if srv_mod is not None and hasattr(srv_mod, "_get_account_ledger"):
        return srv_mod._get_account_ledger()
    _SYNC_LEDGER = AccountLedger()
    return _SYNC_LEDGER


def set_sync_test_paths(
    *,
    ledger: Optional[AccountLedger] = None,
    config_path: Optional[Path] = None,
    alloc_state_path: Optional[Path] = None,
    primary_factor_path: Optional[Path] = None,
    shadow_tracker_path: Optional[Path] = None,
    shadow_alloc_path: Optional[Path] = None,
    shadow_factor_path: Optional[Path] = None,
    shadow_report_path: Optional[Path] = None,
) -> None:
    """Allow isolated testing against temporary DB/config files."""
    global _SYNC_LEDGER, _SYNC_CONFIG_PATH, _SYNC_ALLOC_STATE_PATH, _SYNC_PRIMARY_FACTOR_PATH
    global _SYNC_SHADOW_TRACKER_PATH, _SYNC_SHADOW_ALLOC_PATH, _SYNC_SHADOW_FACTOR_PATH, _SYNC_SHADOW_REPORT_PATH
    if ledger is not None:
        _SYNC_LEDGER = ledger
    if config_path is not None:
        _SYNC_CONFIG_PATH = config_path
    if alloc_state_path is not None:
        _SYNC_ALLOC_STATE_PATH = alloc_state_path
    if primary_factor_path is not None:
        _SYNC_PRIMARY_FACTOR_PATH = primary_factor_path
    if shadow_tracker_path is not None:
        _SYNC_SHADOW_TRACKER_PATH = shadow_tracker_path
    if shadow_alloc_path is not None:
        _SYNC_SHADOW_ALLOC_PATH = shadow_alloc_path
    if shadow_factor_path is not None:
        _SYNC_SHADOW_FACTOR_PATH = shadow_factor_path
    if shadow_report_path is not None:
        _SYNC_SHADOW_REPORT_PATH = shadow_report_path


class PairDeviceRequest(BaseModel):
    pairing_code: str = Field(..., min_length=4, max_length=32)
    device_name: str = Field("android-phone", min_length=1, max_length=80)
    device_id: Optional[str] = Field(None, max_length=64)


class PushSyncOperation(BaseModel):
    op_id: str = Field(..., min_length=4, max_length=128)
    device_seq: Optional[int] = Field(None, ge=0)
    op_type: str = Field(..., min_length=2, max_length=64)
    account: str = Field("real", min_length=1, max_length=32)
    base_account_version: Optional[int] = Field(None, ge=1)
    payload: Dict[str, Any] = Field(default_factory=dict)


class PushSyncRequest(BaseModel):
    ledger_epoch: str = Field(..., min_length=1, max_length=128)
    operations: list[Any] = Field(..., min_length=1, max_length=50)


def _require_sync_device(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    auth = str(authorization or "")
    scheme, _, supplied = auth.partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        raise HTTPException(
            status_code=401,
            detail="AUTH_EXPIRED",
            headers={"WWW-Authenticate": "Bearer"},
        )
    device = get_sync_ledger().authenticate_device(supplied.strip())
    if device is None:
        raise HTTPException(
            status_code=401,
            detail="AUTH_EXPIRED",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if device.get("status") != "active":
        raise HTTPException(status_code=403, detail="DEVICE_REVOKED")
    return device


router = APIRouter(prefix="/api/sync", tags=["sync"])


@router.post("/pair")
async def pair_device_api(body: PairDeviceRequest = Body(...)) -> Dict[str, Any]:
    def _do() -> Dict[str, Any]:
        return get_sync_ledger().pair_device(
            body.pairing_code,
            device_name=body.device_name,
            device_id=body.device_id,
        )

    try:
        info = await asyncio.to_thread(_do)
        return {"ok": True, **info}
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/handshake")
async def handshake_api(device: Dict[str, Any] = Depends(_require_sync_device)) -> Dict[str, Any]:
    payload = await asyncio.to_thread(
        build_handshake_payload,
        get_sync_ledger(),
        config_path=_SYNC_CONFIG_PATH,
        alloc_state_path=_SYNC_ALLOC_STATE_PATH,
        primary_factor_path=_SYNC_PRIMARY_FACTOR_PATH,
        shadow_tracker_path=_SYNC_SHADOW_TRACKER_PATH,
        shadow_alloc_path=_SYNC_SHADOW_ALLOC_PATH,
        shadow_factor_path=_SYNC_SHADOW_FACTOR_PATH,
        shadow_report_path=_SYNC_SHADOW_REPORT_PATH,
        sync_port=_SYNC_PORT,
    )
    payload["device_id"] = device["device_id"]
    payload["device_role"] = device["role"]
    payload["push_enabled"] = device["role"] in {"mobile_sync", "mobile_rw"}
    return payload


@router.get("/endpoints")
async def endpoints_api(_device: Dict[str, Any] = Depends(_require_sync_device)) -> Dict[str, Any]:
    hs = await asyncio.to_thread(get_sync_ledger().get_sync_handshake)
    endpoints = await asyncio.to_thread(detect_local_endpoints, _SYNC_PORT)
    return {
        "ok": True,
        "server_id": str(hs.get("server_id") or ""),
        "ledger_epoch": str(hs.get("ledger_epoch") or ""),
        "sync_port": int(_SYNC_PORT),
        "mdns_service_type": MDNS_SERVICE_TYPE,
        "endpoints": endpoints,
    }


@router.get("/devices/self")
async def device_self_api(device: Dict[str, Any] = Depends(_require_sync_device)) -> Dict[str, Any]:
    role = str(device.get("role") or "mobile_readonly")
    return {
        "ok": True,
        "device_id": str(device.get("device_id") or ""),
        "device_name": str(device.get("device_name") or ""),
        "role": role,
        "status": str(device.get("status") or ""),
        "push_enabled": role in {"mobile_sync", "mobile_rw"},
        "created_at": str(device.get("created_at") or ""),
        "last_seen_at": str(device.get("last_seen_at") or ""),
    }


@router.post("/devices/self/revoke")
async def device_self_revoke_api(device: Dict[str, Any] = Depends(_require_sync_device)) -> Dict[str, Any]:
    dev_id = str(device.get("device_id") or "")
    ok = await asyncio.to_thread(get_sync_ledger().revoke_device, dev_id)
    stream_hub.notify_now()
    return {"ok": True, "revoked": bool(ok), "device_id": dev_id}


@router.get("/strategy_mirror")
async def strategy_mirror_api(device: Dict[str, Any] = Depends(_require_sync_device)) -> Dict[str, Any]:
    try:
        payload = await asyncio.to_thread(
            build_strategy_mirror_payload,
            get_sync_ledger(),
            config_path=_SYNC_CONFIG_PATH,
            alloc_state_path=_SYNC_ALLOC_STATE_PATH,
            primary_factor_path=_SYNC_PRIMARY_FACTOR_PATH,
            shadow_tracker_path=_SYNC_SHADOW_TRACKER_PATH,
            shadow_alloc_path=_SYNC_SHADOW_ALLOC_PATH,
            shadow_factor_path=_SYNC_SHADOW_FACTOR_PATH,
            shadow_report_path=_SYNC_SHADOW_REPORT_PATH,
        )
    except StrategyMirrorReadError as exc:
        raise HTTPException(status_code=503, detail=f"STRATEGY_MIRROR_UNAVAILABLE: {exc}") from exc
    return {"ok": True, "device_id": device["device_id"], **payload}


@router.get("/snapshot")
async def snapshot_api(
    trades_limit: int = Query(200, ge=1, le=2000),
    device: Dict[str, Any] = Depends(_require_sync_device),
) -> Dict[str, Any]:
    payload = await asyncio.to_thread(
        build_snapshot_payload,
        get_sync_ledger(),
        trades_limit=trades_limit,
        config_path=_SYNC_CONFIG_PATH,
        alloc_state_path=_SYNC_ALLOC_STATE_PATH,
    )
    payload["device_id"] = device["device_id"]
    return payload


@router.get("/pull")
async def pull_api(
    since_seq: int = Query(0, ge=0),
    expected_epoch: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
    device: Dict[str, Any] = Depends(_require_sync_device),
) -> Dict[str, Any]:
    try:
        payload = await asyncio.to_thread(
            build_pull_payload,
            get_sync_ledger(),
            since_seq=since_seq,
            expected_epoch=expected_epoch,
            limit=limit,
        )
        payload["device_id"] = device["device_id"]
        return payload
    except ValueError as exc:
        msg = str(exc)
        if msg == "cursor_expired":
            raise HTTPException(status_code=410, detail="CURSOR_EXPIRED") from exc
        if msg.startswith("ledger_epoch_mismatch"):
            raise HTTPException(status_code=409, detail=msg) from exc
        raise HTTPException(status_code=400, detail=msg) from exc


@router.post("/push")
async def push_api(
    body: PushSyncRequest = Body(...),
    device: Dict[str, Any] = Depends(_require_sync_device),
) -> Dict[str, Any]:
    if str(device.get("role") or "") not in {"mobile_sync", "mobile_rw"}:
        raise HTTPException(status_code=403, detail="WRITE_FORBIDDEN")
    ops = list(body.operations)
    try:
        res = await asyncio.to_thread(
            process_push_payload,
            get_sync_ledger(),
            device_id=device["device_id"],
            ledger_epoch=body.ledger_epoch,
            operations=ops,
        )
        res["device_id"] = device["device_id"]
        stream_hub.notify_now()
        return res
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("ledger_epoch_mismatch"):
            raise HTTPException(status_code=409, detail=msg) from exc
        raise HTTPException(status_code=400, detail=msg) from exc


@router.websocket("/stream")
async def stream_ws(websocket: WebSocket) -> None:
    # Independent WS authentication strictly from Authorization header BEFORE accept()
    # (query-string tokens are intentionally rejected to avoid leaking secrets in URLs/logs).
    # Note: per ASGI spec, closing before accept() surfaces as an HTTP 403 handshake rejection
    # on the wire; post-accept live revocation delivers the requested 4403 application close code.
    auth = str(websocket.headers.get("authorization") or "")
    scheme, _, supplied = auth.partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        await websocket.close(code=4401, reason="AUTH_EXPIRED")
        return

    device = await asyncio.to_thread(get_sync_ledger().authenticate_device, supplied.strip())
    if device is None:
        await websocket.close(code=4401, reason="AUTH_EXPIRED")
        return
    if device.get("status") != "active":
        await websocket.close(code=4403, reason="DEVICE_REVOKED")
        return

    await websocket.accept()
    hs = await asyncio.to_thread(
        build_handshake_payload,
        get_sync_ledger(),
        config_path=_SYNC_CONFIG_PATH,
        alloc_state_path=_SYNC_ALLOC_STATE_PATH,
        primary_factor_path=_SYNC_PRIMARY_FACTOR_PATH,
        shadow_tracker_path=_SYNC_SHADOW_TRACKER_PATH,
        shadow_alloc_path=_SYNC_SHADOW_ALLOC_PATH,
        shadow_factor_path=_SYNC_SHADOW_FACTOR_PATH,
        shadow_report_path=_SYNC_SHADOW_REPORT_PATH,
    )
    role = str(device.get("role") or "mobile_readonly")
    cur_strategy_hash = str(hs.get("strategy_mirror_hash") or "")
    client = _StreamClient(
        websocket=websocket,
        device_id=str(device["device_id"]),
        role=role,
        last_seq=int(hs.get("latest_seq") or 0),
        last_epoch=str(hs.get("ledger_epoch") or ""),
        last_strategy_hash=cur_strategy_hash,
    )
    connected_ok = await client.send_json_safe(
        {
            "type": "connected",
            "server_id": str(hs.get("server_id") or ""),
            "ledger_epoch": client.last_epoch,
            "latest_seq": client.last_seq,
            "strategy_mirror_hash": cur_strategy_hash,
            "account_versions": hs.get("account_versions") or {},
            "device_id": client.device_id,
            "device_role": role,
            "push_enabled": role in {"mobile_sync", "mobile_rw"},
            "server_time": _utc_now_iso(),
        }
    )
    if not connected_ok:
        return

    await stream_hub.register(client)
    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                msg = json.loads(raw_text)
            except Exception:
                continue
            if isinstance(msg, dict) and str(msg.get("type") or "").lower() == "ping":
                await client.send_json_safe({"type": "pong", "server_time": _utc_now_iso()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        await stream_hub.unregister(client)


class SyncDiscoveryAdvertiser:
    """Optional mDNS advertiser for _openinvest-sync._tcp.local. (graceful no-op without zeroconf)."""

    def __init__(self) -> None:
        self._zeroconf: Any = None
        self._info: Any = None

    def start(self, ledger: AccountLedger, port: int = DEFAULT_SYNC_PORT) -> bool:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return False
        enabled_env = os.getenv("OPENINVEST_SYNC_DISCOVERY_ENABLED", "1").strip().lower()
        if enabled_env in {"0", "false", "no", "off"}:
            return False
        try:
            import socket
            from zeroconf import ServiceInfo, Zeroconf  # type: ignore[import-not-found]
        except Exception:
            return False
        try:
            beacon = build_discovery_beacon(ledger, port=port)
            endpoints = detect_local_endpoints(port=port)
            lan_ip = next(
                (
                    e["url"].split("://", 1)[1].split(":", 1)[0]
                    for e in endpoints
                    if e.get("kind") == "lan"
                ),
                "",
            )
            if not lan_ip:
                return False
            short_id = (beacon["server_id"] or "desktop")[:8]
            service_name = f"OpenInvest-{short_id}.{MDNS_SERVICE_TYPE}"
            props = {k: str(v).encode("utf-8") for k, v in beacon.items()}
            info = ServiceInfo(
                type_=MDNS_SERVICE_TYPE,
                name=service_name,
                addresses=[socket.inet_aton(lan_ip)],
                port=int(port),
                properties=props,
            )
            zc = Zeroconf()
            self._zeroconf = zc
            self._info = info
            zc.register_service(info)
            return True
        except Exception:
            self.stop()
            return False

    def stop(self) -> None:
        zc = self._zeroconf
        info = self._info
        self._zeroconf = None
        self._info = None
        if zc is None:
            return
        try:
            if info is not None:
                zc.unregister_service(info)
        except Exception:
            pass
        try:
            zc.close()
        except Exception:
            pass


discovery_advertiser = SyncDiscoveryAdvertiser()


@asynccontextmanager
async def _sync_lifespan(_app: FastAPI):
    try:
        await asyncio.to_thread(discovery_advertiser.start, get_sync_ledger(), _SYNC_PORT)
    except Exception:
        pass
    try:
        yield
    finally:
        await asyncio.to_thread(discovery_advertiser.stop)
        await stream_hub.shutdown()


app = FastAPI(
    title="openInvest Sync Server",
    description="Dedicated minimal sync API for LAN / Tailscale direct mobile pairing & real-time sync",
    version="0.3.0",
    lifespan=_sync_lifespan,
)


@app.get("/api/health")
async def sync_health() -> Dict[str, Any]:
    return {"ok": True, "service": "openinvest-sync", "protocol_version": 1}


app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("OPENINVEST_SYNC_HOST", "0.0.0.0")
    port = int(os.getenv("OPENINVEST_SYNC_PORT", "8766"))
    _SYNC_PORT = port
    uvicorn.run(app, host=host, port=port, log_level="info")
