"""Windows system-tray integration for the desktop monitor."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

_LAUNCHER_DENSITIES = ("xxxhdpi", "xxhdpi", "xhdpi", "hdpi", "mdpi")


def find_apk_launcher_icon(project_root: Path) -> Optional[Path]:
    """Return the highest-density launcher icon used by the Android APK."""
    resource_root = project_root / "app" / "app" / "src" / "main" / "res"
    for density in _LAUNCHER_DENSITIES:
        candidate = resource_root / f"mipmap-{density}" / "ic_launcher.webp"
        if candidate.is_file():
            return candidate
    return None


def format_tray_device_label(device: Dict[str, Any]) -> str:
    """Format a compact tray menu label for a paired Android device."""
    name = str(device.get("device_name") or device.get("device_id") or "Android").strip()
    role = str(device.get("role") or "mobile_readonly").strip().lower()
    role_short = "双向" if role in {"mobile_sync", "mobile_rw"} else "只读"
    return f"📱 {name} [{role_short}]"


def _safe_active_devices(devices: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if not devices:
        return []
    return [d for d in devices if isinstance(d, dict) and str(d.get("status") or "") == "active"]


def build_paired_device_menu_items(
    pystray_mod: Any,
    devices: Optional[List[Dict[str, Any]]],
    emit: Callable[[str], Callable[..., None]],
) -> List[Any]:
    """Build dynamic tray menu entries for active paired APK devices."""
    active = _safe_active_devices(devices)
    if not active:
        return [pystray_mod.MenuItem("已配对手机：无", None, enabled=False)]

    items: List[Any] = []
    for dev in active:
        dev_id = str(dev.get("device_id") or "").strip()
        if not dev_id:
            continue
        role = str(dev.get("role") or "mobile_readonly").strip().lower()
        is_rw = role in {"mobile_sync", "mobile_rw"}
        next_role = "mobile_readonly" if is_rw else "mobile_sync"
        toggle_label = "切为只读镜像" if is_rw else "升为双向同步"
        submenu = pystray_mod.Menu(
            pystray_mod.MenuItem("一键吊销授权", emit(f"revoke_device:{dev_id}")),
            pystray_mod.MenuItem(toggle_label, emit(f"toggle_device_role:{dev_id}:{next_role}")),
        )
        items.append(pystray_mod.MenuItem(format_tray_device_label(dev), submenu))
    if not items:
        return [pystray_mod.MenuItem("已配对手机：无", None, enabled=False)]
    return items


class TrayController:
    """Own a pystray icon without calling Tk from the tray worker thread."""

    def __init__(
        self,
        project_root: Path,
        command_sink: Callable[[str], None],
        devices_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self.project_root = project_root
        self.command_sink = command_sink
        self.devices_provider = devices_provider
        self.icon = None

    @property
    def active(self) -> bool:
        return self.icon is not None

    def _read_devices_safe(self) -> List[Dict[str, Any]]:
        if self.devices_provider is None:
            return []
        try:
            return list(self.devices_provider() or [])
        except Exception as exc:
            log.debug("Failed to read paired devices for tray menu: %s", exc)
            return []

    def _format_title(self, devices: Optional[List[Dict[str, Any]]] = None) -> str:
        if self.devices_provider is None:
            return "OpenInvest 标的监控"
        active_count = len(_safe_active_devices(devices if devices is not None else self._read_devices_safe()))
        if active_count > 0:
            return f"OpenInvest 标的监控 (已配对 {active_count} 台手机)"
        return "OpenInvest 标的监控 (未配对手机)"

    def update_menu(self) -> None:
        icon = self.icon
        if icon is None:
            return
        try:
            icon.title = self._format_title()
        except Exception as exc:
            log.debug("Failed to update tray title: %s", exc)
        try:
            if hasattr(icon, "update_menu"):
                icon.update_menu()
        except Exception as exc:
            log.debug("Failed to refresh tray menu: %s", exc)

    def start(self) -> bool:
        if self.active:
            return True
        icon_path = find_apk_launcher_icon(self.project_root)
        if icon_path is None:
            log.warning("APK launcher icon not found; tray mode disabled")
            return False
        try:
            import pystray
            from PIL import Image

            with Image.open(icon_path) as source:
                image = source.convert("RGBA").copy()

            def emit(command: str):
                def callback(_icon=None, _item=None) -> None:
                    self.command_sink(command)

                return callback

            if self.devices_provider is None:
                menu = pystray.Menu(
                    pystray.MenuItem("显示窗口", emit("show"), default=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("退出 OpenInvest", emit("quit")),
                )
                title = "OpenInvest 标的监控"
            else:
                def _menu_items():
                    devices = self._read_devices_safe()
                    items: List[Any] = [
                        pystray.MenuItem("显示窗口", emit("show"), default=True),
                        pystray.MenuItem("手机配对与设备管理...", emit("open_sync_pair")),
                        pystray.Menu.SEPARATOR,
                    ]
                    items.extend(build_paired_device_menu_items(pystray, devices, emit))
                    items.extend(
                        [
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem("退出 OpenInvest", emit("quit")),
                        ]
                    )
                    return items

                menu = pystray.Menu(_menu_items)
                title = self._format_title()

            self.icon = pystray.Icon(
                "OpenInvest",
                image,
                title,
                menu,
            )
            self.icon.run_detached()
            return True
        except Exception as exc:
            self.icon = None
            log.warning("System tray initialization failed: %s", exc)
            return False

    def stop(self) -> None:
        icon, self.icon = self.icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception as exc:
                log.debug("System tray shutdown failed: %s", exc)


__all__ = [
    "TrayController",
    "build_paired_device_menu_items",
    "find_apk_launcher_icon",
    "format_tray_device_label",
]
