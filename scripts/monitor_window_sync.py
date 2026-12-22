"""Mobile sync pairing & device management dialog mixin for the desktop monitor window."""
from __future__ import annotations

from datetime import datetime, timezone
import threading
import tkinter as tk
from tkinter import messagebox
from typing import Any, Dict, List, Optional
import urllib.request

from db.account_ledger import AccountLedger
from scripts.monitor_window_constants import (
    BLUE,
    BOARD_BG,
    DOWN_FG,
    LINE,
    MUTED,
    PANEL_BG,
    SOFT_BLUE,
    TEXT,
    UP_FG,
)
from services.sync_service import DEFAULT_SYNC_PORT, create_pairing_session


def format_countdown(expires_at_iso: str, now: Optional[datetime] = None) -> tuple[str, bool]:
    """Return (display_label, is_expired) for an ISO expiry timestamp."""
    raw = str(expires_at_iso or "").strip()
    if not raw:
        return ("未知", True)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cur = now or datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        remaining = int((dt - cur).total_seconds())
    except Exception:
        return ("未知", True)
    if remaining <= 0:
        return ("已过期", True)
    mins, secs = divmod(remaining, 60)
    return (f"剩余 {mins:02d}:{secs:02d}", False)


def format_device_role_label(role: str) -> str:
    norm = str(role or "").strip().lower()
    if norm in {"mobile_sync", "mobile_rw"}:
        return "双向同步 (mobile_sync)"
    return "只读镜像 (mobile_readonly)"


def next_toggle_role(role: str) -> str:
    norm = str(role or "").strip().lower()
    if norm in {"mobile_sync", "mobile_rw"}:
        return "mobile_readonly"
    return "mobile_sync"


def check_sync_server_health(port: int = DEFAULT_SYNC_PORT, timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/api/health", timeout=timeout) as resp:
            return int(getattr(resp, "status", 0)) == 200
    except Exception:
        return False


def _open_ledger(db_path: Optional[str] = None) -> AccountLedger:
    return AccountLedger(db_path) if db_path else AccountLedger()


def create_desktop_pairing(
    role: str = "mobile_sync",
    *,
    db_path: Optional[str] = None,
    port: int = DEFAULT_SYNC_PORT,
    ttl_seconds: int = 300,
) -> Dict[str, Any]:
    with _open_ledger(db_path) as ledger:
        return create_pairing_session(ledger, port=int(port), ttl_seconds=int(ttl_seconds), role=role)


def list_desktop_devices(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with _open_ledger(db_path) as ledger:
        return ledger.list_devices()


def update_desktop_device_role(device_id: str, role: str, *, db_path: Optional[str] = None) -> bool:
    with _open_ledger(db_path) as ledger:
        return bool(ledger.set_device_role(str(device_id).strip(), str(role).strip()))


def revoke_desktop_device(device_id: str, *, db_path: Optional[str] = None) -> bool:
    with _open_ledger(db_path) as ledger:
        return bool(ledger.revoke_device(str(device_id).strip()))


class MonitorSyncMixin:
    """Provides a lightweight Tkinter dialog for pairing codes and paired device control."""

    def _open_sync_pair_dialog(self) -> None:
        if getattr(self, "demo", False):
            messagebox.showinfo("演示模式", "演示模式下不支持读写同步设备账本", parent=self.root)
            return

        existing: Optional[tk.Toplevel] = getattr(self, "sync_dialog", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except tk.TclError:
                pass

        win = tk.Toplevel(self.root)
        self.sync_dialog = win
        win.title("手机直连配对与设备管理")
        win.configure(bg=BOARD_BG)
        win.resizable(False, True)
        w, h = 420, 540
        try:
            rx = self.root.winfo_rootx()
            ry = self.root.winfo_rooty()
            rw = self.root.winfo_width()
            sx = max(20, rx + (rw - w) // 2)
            sy = max(20, ry + 40)
            win.geometry(f"{w}x{h}+{sx}+{sy}")
        except tk.TclError:
            win.geometry(f"{w}x{h}")
        win.transient(self.root)

        state: Dict[str, Any] = {
            "expires_at": "",
            "pairing_code": "",
            "primary_url": "",
            "backup_url": "",
            "timer_id": None,
        }

        def _on_close() -> None:
            tid = state.get("timer_id")
            if tid is not None:
                try:
                    win.after_cancel(tid)
                except Exception:
                    pass
                state["timer_id"] = None
            self._sync_dialog_refresh_cb = None
            self.sync_dialog = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", _on_close)

        # --- Header / service status banner ---
        header = tk.Frame(win, bg=PANEL_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=LINE)
        header.pack(fill=tk.X)
        tk.Label(
            header,
            text="手机直连配对",
            bg=PANEL_BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side=tk.LEFT)
        status_badge = tk.Label(
            header,
            text="检测服务中...",
            bg="#eef2f7",
            fg=MUTED,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=3,
        )
        status_badge.pack(side=tk.RIGHT)

        def _refresh_health() -> None:
            def _worker() -> None:
                ok = check_sync_server_health(DEFAULT_SYNC_PORT)

                def _apply() -> None:
                    if not win.winfo_exists():
                        return
                    if ok:
                        status_badge.configure(
                            text=f"同步服务运行中 (:{DEFAULT_SYNC_PORT})",
                            bg="#ecfdf3",
                            fg=UP_FG,
                        )
                    else:
                        status_badge.configure(
                            text=f"同步服务未启动 (:{DEFAULT_SYNC_PORT})",
                            bg="#fef3f2",
                            fg=DOWN_FG,
                        )

                try:
                    win.after(0, _apply)
                except tk.TclError:
                    pass

            threading.Thread(target=_worker, daemon=True).start()

        # --- Pairing code generation card ---
        pair_card = tk.Frame(win, bg=PANEL_BG, padx=14, pady=12, highlightthickness=1, highlightbackground=LINE)
        pair_card.pack(fill=tk.X, padx=12, pady=(10, 6))

        tk.Label(
            pair_card,
            text="生成一次性 6 位配对码（5 分钟有效）",
            bg=PANEL_BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor=tk.W)

        role_var = tk.StringVar(value="mobile_sync")
        role_row = tk.Frame(pair_card, bg=PANEL_BG)
        role_row.pack(fill=tk.X, pady=(6, 8))
        for val, lbl in (("mobile_sync", "双向同步 (mobile_sync)"), ("mobile_readonly", "只读镜像 (mobile_readonly)")):
            tk.Radiobutton(
                role_row,
                text=lbl,
                variable=role_var,
                value=val,
                bg=PANEL_BG,
                fg=TEXT,
                activebackground=PANEL_BG,
                selectcolor=SOFT_BLUE,
                font=("Microsoft YaHei UI", 8),
                cursor="hand2",
            ).pack(side=tk.LEFT, padx=(0, 10))

        code_box = tk.Frame(pair_card, bg="#f8fafc", padx=12, pady=10, highlightthickness=1, highlightbackground=LINE)
        code_box.pack(fill=tk.X)

        code_lbl = tk.Label(
            code_box,
            text="------",
            bg="#f8fafc",
            fg=BLUE,
            font=("Consolas", 22, "bold"),
        )
        code_lbl.pack()

        countdown_lbl = tk.Label(
            code_box,
            text="点击下方按钮生成配对码",
            bg="#f8fafc",
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        )
        countdown_lbl.pack(pady=(2, 0))

        addr_lbl = tk.Label(
            pair_card,
            text="局域网地址：-   |   Tailscale：-",
            bg=PANEL_BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
            justify=tk.LEFT,
            wraplength=365,
        )
        addr_lbl.pack(anchor=tk.W, pady=(8, 6))

        def _copy_text(value: str, label: str) -> None:
            if not value:
                messagebox.showinfo("提示", f"当前没有可复制的{label}", parent=win)
                return
            try:
                win.clipboard_clear()
                win.clipboard_append(value)
                win.update_idletasks()
                countdown_lbl.configure(text=f"已复制{label}: {value}", fg=UP_FG)
            except Exception as exc:
                messagebox.showerror("复制失败", str(exc), parent=win)

        def _tick_countdown() -> None:
            if not win.winfo_exists():
                return
            exp = state.get("expires_at", "")
            if not exp:
                return
            text, expired = format_countdown(exp)
            if expired:
                countdown_lbl.configure(text=f"配对码{text}，请重新生成", fg=DOWN_FG)
                code_lbl.configure(fg=MUTED)
                state["timer_id"] = None
                return
            countdown_lbl.configure(text=f"有效期{text}", fg=UP_FG)
            state["timer_id"] = win.after(1000, _tick_countdown)

        def _generate_code() -> None:
            tid = state.get("timer_id")
            if tid is not None:
                try:
                    win.after_cancel(tid)
                except Exception:
                    pass
                state["timer_id"] = None
            try:
                info = create_desktop_pairing(role=role_var.get(), port=DEFAULT_SYNC_PORT)
            except Exception as exc:
                messagebox.showerror("生成失败", f"无法生成配对码：{exc}", parent=win)
                return
            code = str(info.get("pairing_code") or "")
            primary = str(info.get("primary_url") or "")
            backup = str(info.get("backup_url") or "")
            state.update(
                {
                    "pairing_code": code,
                    "primary_url": primary,
                    "backup_url": backup,
                    "expires_at": str(info.get("expires_at") or ""),
                }
            )
            code_lbl.configure(text=code or "------", fg=BLUE)
            addr_lbl.configure(
                text=f"局域网地址：{primary or '未检测到'}\nTailscale 备用：{backup or '未检测到'}"
            )
            _tick_countdown()
            _refresh_health()

        btn_row = tk.Frame(pair_card, bg=PANEL_BG)
        btn_row.pack(fill=tk.X)

        tk.Button(
            btn_row,
            text="生成 6 位配对码",
            command=_generate_code,
            bg=BLUE,
            fg="#ffffff",
            activebackground="#2563eb",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Button(
            btn_row,
            text="复制配对码",
            command=lambda: _copy_text(str(state.get("pairing_code") or ""), "配对码"),
            bg="#eef2f7",
            fg=TEXT,
            activebackground="#e2e8f0",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 8),
            padx=10,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(6, 0))

        tk.Button(
            btn_row,
            text="复制局域网地址",
            command=lambda: _copy_text(str(state.get("primary_url") or ""), "局域网地址"),
            bg="#eef2f7",
            fg=TEXT,
            activebackground="#e2e8f0",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 8),
            padx=10,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(6, 0))

        # --- Paired devices list card ---
        dev_card = tk.Frame(win, bg=PANEL_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=LINE)
        dev_card.pack(fill=tk.BOTH, expand=True, padx=12, pady=(6, 12))

        dev_hdr = tk.Frame(dev_card, bg=PANEL_BG)
        dev_hdr.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            dev_hdr,
            text="已配对设备",
            bg=PANEL_BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        list_canvas = tk.Canvas(dev_card, bg=PANEL_BG, highlightthickness=0)
        list_scroll = tk.Scrollbar(dev_card, orient=tk.VERTICAL, command=list_canvas.yview)
        list_inner = tk.Frame(list_canvas, bg=PANEL_BG)
        list_inner.bind(
            "<Configure>",
            lambda _e: list_canvas.configure(scrollregion=list_canvas.bbox("all")),
        )
        list_win_id = list_canvas.create_window((0, 0), window=list_inner, anchor=tk.NW)
        list_canvas.bind(
            "<Configure>",
            lambda e: list_canvas.itemconfigure(list_win_id, width=e.width),
        )
        list_canvas.configure(yscrollcommand=list_scroll.set)
        list_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        list_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def _render_devices() -> None:
            if not win.winfo_exists():
                return
            for child in list_inner.winfo_children():
                child.destroy()
            try:
                devices = list_desktop_devices()
            except Exception as exc:
                tk.Label(
                    list_inner,
                    text=f"读取设备列表失败：{exc}",
                    bg=PANEL_BG,
                    fg=DOWN_FG,
                    font=("Microsoft YaHei UI", 8),
                ).pack(anchor=tk.W, pady=6)
                return
            if not devices:
                tk.Label(
                    list_inner,
                    text="暂无已配对手机设备",
                    bg=PANEL_BG,
                    fg=MUTED,
                    font=("Microsoft YaHei UI", 8),
                ).pack(anchor=tk.W, pady=8)
                return

            for dev in devices:
                dev_id = str(dev.get("device_id") or "")
                dev_name = str(dev.get("device_name") or dev_id)
                role = str(dev.get("role") or "mobile_readonly")
                status = str(dev.get("status") or "")
                last_seen = str(dev.get("last_seen_at") or "-")
                is_active = status == "active"

                row = tk.Frame(
                    list_inner,
                    bg="#f8fafc" if is_active else "#f4f4f5",
                    padx=10,
                    pady=8,
                    highlightthickness=1,
                    highlightbackground=LINE,
                )
                row.pack(fill=tk.X, pady=(0, 6))

                top_r = tk.Frame(row, bg=row["bg"])
                top_r.pack(fill=tk.X)
                tk.Label(
                    top_r,
                    text=dev_name,
                    bg=row["bg"],
                    fg=TEXT if is_active else MUTED,
                    font=("Microsoft YaHei UI", 8, "bold"),
                ).pack(side=tk.LEFT)
                tk.Label(
                    top_r,
                    text="在线/有效" if is_active else "已吊销",
                    bg="#ecfdf3" if is_active else "#fee4e2",
                    fg=UP_FG if is_active else DOWN_FG,
                    font=("Microsoft YaHei UI", 7, "bold"),
                    padx=6,
                    pady=1,
                ).pack(side=tk.RIGHT)

                tk.Label(
                    row,
                    text=f"ID: {dev_id}  |  {format_device_role_label(role)}\n最近活跃: {last_seen}",
                    bg=row["bg"],
                    fg=MUTED,
                    font=("Microsoft YaHei UI", 7),
                    justify=tk.LEFT,
                ).pack(anchor=tk.W, pady=(2, 4))

                if is_active:
                    act_r = tk.Frame(row, bg=row["bg"])
                    act_r.pack(fill=tk.X)
                    target_role = next_toggle_role(role)
                    toggle_lbl = "升为双向" if target_role == "mobile_sync" else "切为只读"

                    def _do_toggle(d_id: str = dev_id, new_role: str = target_role) -> None:
                        try:
                            update_desktop_device_role(d_id, new_role)
                            _render_devices()
                            tray = getattr(self, "tray_controller", None)
                            if tray is not None:
                                tray.update_menu()
                        except Exception as exc:
                            messagebox.showerror("更新失败", str(exc), parent=win)

                    def _do_revoke(d_id: str = dev_id, d_name: str = dev_name) -> None:
                        if not messagebox.askyesno("确认吊销", f"确定吊销设备「{d_name}」的同步授权？", parent=win):
                            return
                        try:
                            revoke_desktop_device(d_id)
                            _render_devices()
                            tray = getattr(self, "tray_controller", None)
                            if tray is not None:
                                tray.update_menu()
                        except Exception as exc:
                            messagebox.showerror("吊销失败", str(exc), parent=win)

                    tk.Button(
                        act_r,
                        text=toggle_lbl,
                        command=_do_toggle,
                        bg="#eef6ff",
                        fg=BLUE,
                        activebackground="#dcebff",
                        relief=tk.FLAT,
                        font=("Microsoft YaHei UI", 7, "bold"),
                        padx=8,
                        pady=3,
                        cursor="hand2",
                    ).pack(side=tk.LEFT)
                    tk.Button(
                        act_r,
                        text="吊销",
                        command=_do_revoke,
                        bg="#fef3f2",
                        fg=DOWN_FG,
                        activebackground="#fee4e2",
                        relief=tk.FLAT,
                        font=("Microsoft YaHei UI", 7, "bold"),
                        padx=8,
                        pady=3,
                        cursor="hand2",
                    ).pack(side=tk.LEFT, padx=(6, 0))

        tk.Button(
            dev_hdr,
            text="刷新",
            command=lambda: (_refresh_health(), _render_devices()),
            bg="#eef2f7",
            fg=TEXT,
            activebackground="#e2e8f0",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 7, "bold"),
            padx=8,
            pady=2,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

        self._sync_dialog_refresh_cb = _render_devices
        _refresh_health()
        _render_devices()

    def _refresh_sync_dialog_devices(self) -> None:
        cb = getattr(self, "_sync_dialog_refresh_cb", None)
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass


__all__ = [
    "MonitorSyncMixin",
    "check_sync_server_health",
    "create_desktop_pairing",
    "format_countdown",
    "format_device_role_label",
    "list_desktop_devices",
    "next_toggle_role",
    "revoke_desktop_device",
    "update_desktop_device_role",
]
