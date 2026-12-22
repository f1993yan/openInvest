from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from db.account_ledger import AccountLedger
from scripts.monitor_window_sync import (
    create_desktop_pairing,
    format_countdown,
    format_device_role_label,
    list_desktop_devices,
    next_toggle_role,
    revoke_desktop_device,
    update_desktop_device_role,
)


def test_monitor_window_sync_helpers_and_lifecycle(tmp_path: Path) -> None:
    now = datetime(2026, 12, 22, 4, 0, 0, tzinfo=timezone.utc)
    label, expired = format_countdown((now + timedelta(seconds=125)).isoformat(), now=now)
    assert label == "剩余 02:05"
    assert expired is False

    exp_label, exp_flag = format_countdown((now - timedelta(seconds=1)).isoformat(), now=now)
    assert exp_label == "已过期"
    assert exp_flag is True

    assert format_device_role_label("mobile_sync") == "双向同步 (mobile_sync)"
    assert format_device_role_label("mobile_readonly") == "只读镜像 (mobile_readonly)"
    assert next_toggle_role("mobile_sync") == "mobile_readonly"
    assert next_toggle_role("mobile_readonly") == "mobile_sync"

    db_file = str(tmp_path / "accounts.db")
    session = create_desktop_pairing(role="mobile_readonly", db_path=db_file, port=8766)
    code = session["pairing_code"]
    assert len(code) == 6 and code.isdigit()

    with AccountLedger(db_file) as ledger:
        paired = ledger.pair_device(code, device_name="UnitTest-Phone")
    dev_id = paired["device_id"]

    devices = list_desktop_devices(db_path=db_file)
    assert len(devices) == 1
    assert devices[0]["device_id"] == dev_id
    assert devices[0]["role"] == "mobile_readonly"
    assert devices[0]["status"] == "active"

    assert update_desktop_device_role(dev_id, "mobile_sync", db_path=db_file) is True
    assert list_desktop_devices(db_path=db_file)[0]["role"] == "mobile_sync"

    assert revoke_desktop_device(dev_id, db_path=db_file) is True
    assert list_desktop_devices(db_path=db_file)[0]["status"] == "revoked"
