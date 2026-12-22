"""Dual stock-account ledger for committee reliability evaluation.

Two accounts are tracked:
- real: only changes when the user explicitly records executed trades.
- committee: automatically follows committee actions, constrained by cash,
  available holdings, and board-lot rules.

The initial positions are derived from jobs/market_monitor_config.json:
units ~= total_assets * position_pct / avg_cost. The baseline equity
(initial_equity_cny) is the actually-seeded day-0 value (cash + holdings at
cost), NOT total_assets — see _seed_equity.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from utils.sqlite_lifecycle import close_wal_connection, configure_wal_connection, maintain_wal
from utils.safe_persistence import atomic_write_json, json_writer_lock

log = logging.getLogger(__name__)


class TradeConflict(ValueError):
    """A request reuses the identity of an incompatible recorded fill."""


DB_PATH = os.path.join(os.path.dirname(__file__), "accounts.db")

REAL_ACCOUNT = "real"
COMMITTEE_ACCOUNT = "committee"
VALID_ACCOUNTS = {REAL_ACCOUNT, COMMITTEE_ACCOUNT}
SCHEMA_VERSION = 3


@dataclass
class ExecutedTrade:
    account: str
    symbol: str
    direction: str
    units: float
    price: float
    cash_delta: float
    source: str
    note: str = ""
    id: Optional[int] = None
    decision_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    op_id: Optional[str] = None
    server_trade_id: Optional[int] = None
    executed_at: Optional[str] = None
    account_version: Optional[int] = None


class AccountLedger:
    def __init__(self, db_path: Optional[str] = None) -> None:
        path = db_path or DB_PATH
        self.db_path = os.path.abspath(path)
        self._external_sync_enabled = self.db_path == os.path.abspath(DB_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        configure_wal_connection(self.conn)
        self._init_db()
        maintain_wal(self.conn, self.db_path)

    def close(self) -> None:
        """Release the ledger handle and checkpoint an oversized idle WAL."""
        with self._lock:
            conn = getattr(self, "conn", None)
            if conn is None:
                return
            close_wal_connection(conn, self.db_path)
            self.conn = None

    def __enter__(self) -> "AccountLedger":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _init_db(self) -> None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    account TEXT PRIMARY KEY,
                    cash_cny REAL NOT NULL,
                    initial_equity_cny REAL NOT NULL,
                    initialized_from TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            _ensure_column(cur, "accounts", "version", "INTEGER NOT NULL DEFAULT 1")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS holdings (
                    account TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT,
                    market TEXT,
                    sector TEXT,
                    industry TEXT,
                    units REAL NOT NULL,
                    avg_cost REAL NOT NULL,
                    cost_currency TEXT NOT NULL DEFAULT 'CNY',
                    min_lot_size INTEGER NOT NULL DEFAULT 100,
                    version INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (account, symbol)
                )
            """)
            _ensure_column(cur, "holdings", "version", "INTEGER NOT NULL DEFAULT 1")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    account TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    units REAL NOT NULL,
                    price REAL NOT NULL,
                    cash_delta REAL NOT NULL,
                    source TEXT NOT NULL,
                    verdict TEXT,
                    confidence REAL,
                    note TEXT,
                    decision_id TEXT,
                    idempotency_key TEXT,
                    server_trade_id INTEGER,
                    op_id TEXT,
                    executed_at TEXT
                )
            """)
            _ensure_column(cur, "trades", "decision_id", "TEXT")
            _ensure_column(cur, "trades", "idempotency_key", "TEXT")
            _ensure_column(cur, "trades", "server_trade_id", "INTEGER")
            _ensure_column(cur, "trades", "op_id", "TEXT")
            _ensure_column(cur, "trades", "executed_at", "TEXT")
            # Non-unique for compatibility with historical duplicate fills.
            cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_account_decision "
                        "ON trades(account, decision_id) WHERE decision_id IS NOT NULL")
            # Protect inserts even from an older client without rewriting history.
            cur.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_duplicate_real_decision
                BEFORE INSERT ON trades
                WHEN NEW.account = 'real' AND NULLIF(NEW.decision_id, '') IS NOT NULL
                     AND EXISTS (SELECT 1 FROM trades
                                 WHERE account = NEW.account AND decision_id = NEW.decision_id)
                BEGIN
                    SELECT RAISE(ABORT, 'real decision already recorded');
                END
            """)
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_idempotency "
                "ON trades(idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_trades_op_id "
                "ON trades(op_id) WHERE op_id IS NOT NULL"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS decisions (
                    decision_id TEXT PRIMARY KEY,
                    analysis_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    confidence REAL,
                    suggested_alloc_cny REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'proposed',
                    executed_trade_id INTEGER,
                    response_reason TEXT,
                    outcome_json TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_decisions_account_ts "
                "ON decisions(account, ts DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_decisions_analysis "
                "ON decisions(analysis_id, account, symbol)"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS cash_settlements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    amount_cny REAL NOT NULL,
                    trade_date TEXT NOT NULL,
                    settle_date TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    settled_at TEXT,
                    trade_id INTEGER
                )
            """)
            _ensure_column(cur, "cash_settlements", "trade_id", "INTEGER")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_pnl (
                    trade_date TEXT NOT NULL,
                    account TEXT NOT NULL,
                    total_value_cny REAL NOT NULL,
                    cash_cny REAL NOT NULL,
                    t2_pending_cash_cny REAL NOT NULL DEFAULT 0,
                    holdings_value_cny REAL NOT NULL,
                    cost_basis_cny REAL NOT NULL,
                    day_pnl_cny REAL,
                    total_pnl_cny REAL NOT NULL,
                    total_pnl_pct REAL NOT NULL,
                    prices_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (trade_date, account)
                )
            """)
            _ensure_column(cur, "daily_pnl", "t2_pending_cash_cny", "REAL NOT NULL DEFAULT 0")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS deleted_holdings (
                    account TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    deleted_at TEXT NOT NULL,
                    PRIMARY KEY (account, symbol)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    op_id TEXT,
                    ledger_epoch TEXT NOT NULL,
                    account TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    entity_id TEXT,
                    account_version INTEGER NOT NULL,
                    payload_version INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL,
                    source_device TEXT NOT NULL DEFAULT 'desktop',
                    created_at TEXT NOT NULL
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sync_events_epoch_seq "
                "ON sync_events(ledger_epoch, seq)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sync_events_op_id "
                "ON sync_events(op_id) WHERE op_id IS NOT NULL"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_operations (
                    op_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    first_event_seq INTEGER,
                    last_event_seq INTEGER,
                    processed_at TEXT NOT NULL,
                    ledger_epoch TEXT NOT NULL DEFAULT ''
                )
            """)
            _ensure_column(cur, "sync_operations", "ledger_epoch", "TEXT NOT NULL DEFAULT ''")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_devices (
                    device_id TEXT PRIMARY KEY,
                    device_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'mobile_readonly',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    revoked_at TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_pairing_codes (
                    code_hash TEXT PRIMARY KEY,
                    role TEXT NOT NULL DEFAULT 'mobile_readonly',
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    used_by_device TEXT
                )
            """)
            self._ensure_sync_metadata(cur)
            self._repair_legacy_unsettled_hk_sells(cur)
            cur.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()

    def _ensure_sync_metadata(self, cur: sqlite3.Cursor, *, rotate_epoch: bool = False) -> tuple[str, str]:
        row_sid = cur.execute("SELECT value FROM sync_metadata WHERE key = 'server_id'").fetchone()
        server_id = str(row_sid["value"]) if row_sid else uuid.uuid4().hex
        if not row_sid:
            cur.execute(
                "INSERT OR IGNORE INTO sync_metadata (key, value) VALUES ('server_id', ?)",
                (server_id,),
            )
        row_ep = cur.execute("SELECT value FROM sync_metadata WHERE key = 'ledger_epoch'").fetchone()
        if rotate_epoch or not row_ep:
            ledger_epoch = uuid.uuid4().hex
            cur.execute(
                "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('ledger_epoch', ?)",
                (ledger_epoch,),
            )
        else:
            ledger_epoch = str(row_ep["value"])
        row_sv = cur.execute("SELECT value FROM sync_metadata WHERE key = 'schema_version'").fetchone()
        if not row_sv or str(row_sv["value"]) != str(SCHEMA_VERSION):
            cur.execute(
                "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
        return server_id, ledger_epoch

    def _bump_account_version(self, cur: sqlite3.Cursor, account: str, now: str) -> int:
        cur.execute(
            "UPDATE accounts SET version = COALESCE(version, 1) + 1, updated_at = ? WHERE account = ?",
            (now, account),
        )
        row = cur.execute("SELECT version FROM accounts WHERE account = ?", (account,)).fetchone()
        return int(row["version"] if row else 1)

    def _emit_event(
        self,
        cur: sqlite3.Cursor,
        *,
        account: str,
        event_type: str,
        entity_id: Optional[str],
        account_version: int,
        payload: Dict[str, Any],
        op_id: Optional[str] = None,
        source_device: str = "desktop",
        ledger_epoch: Optional[str] = None,
        now: Optional[str] = None,
    ) -> int:
        if not ledger_epoch:
            _, ledger_epoch = self._ensure_sync_metadata(cur)
        stamp = now or _now()
        event_id = uuid.uuid4().hex
        res = cur.execute(
            """INSERT INTO sync_events
               (event_id, op_id, ledger_epoch, account, event_type, entity_id,
                account_version, payload_version, payload_json, source_device, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
            (
                event_id,
                op_id,
                ledger_epoch,
                account,
                event_type,
                entity_id,
                int(account_version),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                source_device,
                stamp,
            ),
        )
        return int(res.lastrowid)

    def initialize_from_monitor_config(self, config: Dict[str, Any], *, reset: bool = False) -> bool:
        """Seed both accounts from current monitor config.

        Returns True when initialization writes data, False when existing state
        is kept.
        """
        with self._lock:
            if not reset and self._has_accounts():
                return False
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur.execute("DELETE FROM daily_pnl")
                cur.execute("DELETE FROM decisions")
                cur.execute("DELETE FROM trades")
                cur.execute("DELETE FROM cash_settlements")
                cur.execute("DELETE FROM holdings")
                cur.execute("DELETE FROM accounts")
                cur.execute("DELETE FROM deleted_holdings")
                if reset:
                    cur.execute("DELETE FROM sync_operations")
                _, ledger_epoch = self._ensure_sync_metadata(cur, rotate_epoch=bool(reset))

                cash = float(config.get("cash", 0) or 0)
                t2_pending = max(0.0, float(config.get("t2_pending_cash", 0) or 0))
                total_assets = float(config.get("total_assets", 0) or 0)
                initial_equity = _seed_equity(config) + t2_pending
                now = _now()
                today_iso = date.today().isoformat()
                source = "jobs/market_monitor_config.json"
                for account in (REAL_ACCOUNT, COMMITTEE_ACCOUNT):
                    cur.execute(
                        """INSERT INTO accounts
                           (account, cash_cny, initial_equity_cny, initialized_from, version, created_at, updated_at)
                           VALUES (?, ?, ?, ?, 1, ?, ?)""",
                        (account, cash, initial_equity, source, now, now),
                    )
                    if t2_pending > 0:
                        settle_date = _settlement_date(today_iso, sessions=2, calendar_code="XHKG")
                        cur.execute(
                            """INSERT INTO cash_settlements
                               (account, symbol, amount_cny, trade_date, settle_date, source, status, created_at)
                               VALUES (?, 'INITIAL_SEED', ?, ?, ?, 'initial_seed', 'pending', ?)""",
                            (account, t2_pending, today_iso, settle_date, now),
                        )
                    for stock in list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or []):
                        avg_cost = float(stock.get("cost", 0) or 0)
                        units = _seed_units(stock, total_assets)
                        sym_raw = str(stock.get("symbol", "") or "").strip()
                        mkt_raw = str(stock.get("market") or "").strip().lower()
                        norm_mkt = "hk" if _is_hk_market(sym_raw, mkt_raw) else (mkt_raw or "a")
                        cur.execute(
                            """INSERT INTO holdings
                               (account, symbol, name, market, sector, industry, units, avg_cost,
                                cost_currency, min_lot_size, version)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, 1)""",
                            (
                                account,
                                sym_raw,
                                stock.get("name", ""),
                                norm_mkt,
                                stock.get("sector", ""),
                                stock.get("industry", ""),
                                units,
                                avg_cost,
                                _min_lot_size(stock),
                            ),
                        )
                    self._emit_event(
                        cur,
                        account=account,
                        event_type="LEDGER_EPOCH_RESET",
                        entity_id=ledger_epoch,
                        account_version=1,
                        payload={
                            "ledger_epoch": ledger_epoch,
                            "cash_cny": cash,
                            "t2_pending_cash_cny": t2_pending,
                            "initial_equity_cny": initial_equity,
                            "reset": bool(reset),
                        },
                        ledger_epoch=ledger_epoch,
                        now=now,
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            self.sync_to_config_and_snapshot()

            if self._external_sync_enabled:
                symbols = [
                    s.get("symbol")
                    for s in list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or [])
                    if s.get("symbol")
                ]
                trigger_background_backfill(symbols)
            return True

    def ensure_initialized(self, config: Dict[str, Any]) -> None:
        paired_row = self.conn.execute(
            "SELECT value FROM sync_metadata WHERE key = 'desktop_server_id'"
        ).fetchone()
        if paired_row and str(paired_row["value"] or "").strip():
            return
        self.initialize_from_monitor_config(config, reset=False)
        if _sync_real_from_config_enabled(config):
            self.sync_real_from_monitor_config(config)

    def sync_real_from_monitor_config(self, config: Dict[str, Any]) -> None:
        """Refresh real-account **metadata** from the monitor config.

        Real account 的可信源是用户真实成交（apply_user_trade，source=user_explicit），
        **不是 config**。对于已删除过的标的（记录在 deleted_holdings）不再从旧 config 复活。
        """
        total_assets = float(config.get("total_assets", 0) or 0)
        now = _now()
        stocks = list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or [])
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                existing_rows = {
                    row["symbol"]: dict(row)
                    for row in cur.execute(
                        "SELECT * FROM holdings WHERE account = ?", (REAL_ACCOUNT,)
                    ).fetchall()
                }
                deleted_symbols = {
                    str(row["symbol"]).strip().upper()
                    for row in cur.execute(
                        "SELECT symbol FROM deleted_holdings WHERE account = ?", (REAL_ACCOUNT,)
                    ).fetchall()
                }
                for stock in stocks:
                    symbol = str(stock.get("symbol", "")).strip()
                    if not symbol:
                        continue
                    sym_upper = symbol.upper()
                    if symbol in existing_rows:
                        prev = existing_rows[symbol]
                        new_name = stock.get("name", symbol)
                        new_market = stock.get("market", "a")
                        new_sector = stock.get("sector", "")
                        new_industry = stock.get("industry", "")
                        new_lot = _min_lot_size(stock)
                        if (
                            prev.get("name") != new_name
                            or prev.get("market") != new_market
                            or prev.get("sector") != new_sector
                            or prev.get("industry") != new_industry
                            or int(prev.get("min_lot_size") or 100) != int(new_lot)
                        ):
                            cur.execute(
                                """UPDATE holdings SET name = ?, market = ?, sector = ?,
                                     industry = ?, min_lot_size = ?, version = COALESCE(version, 1) + 1
                                   WHERE account = ? AND symbol = ?""",
                                (new_name, new_market, new_sector, new_industry, new_lot, REAL_ACCOUNT, symbol),
                            )
                            acct_ver = self._bump_account_version(cur, REAL_ACCOUNT, now)
                            self._emit_event(
                                cur,
                                account=REAL_ACCOUNT,
                                event_type="HOLDING_METADATA_UPDATED",
                                entity_id=sym_upper,
                                account_version=acct_ver,
                                payload={
                                    "symbol": sym_upper,
                                    "name": new_name,
                                    "market": new_market,
                                    "sector": new_sector,
                                    "industry": new_industry,
                                    "min_lot_size": new_lot,
                                },
                                now=now,
                            )
                        continue
                    if sym_upper in deleted_symbols:
                        # Explicitly deleted symbol must not be resurrected by stale config.
                        continue
                    avg_cost = float(stock.get("cost", 0) or 0)
                    units = _seed_units(stock, total_assets)
                    mkt_val = "hk" if _is_hk_market(symbol, str(stock.get("market") or "")) else (stock.get("market", "a") or "a")
                    cur.execute(
                        """INSERT INTO holdings
                           (account, symbol, name, market, sector, industry, units, avg_cost,
                            cost_currency, min_lot_size, version)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, 1)""",
                        (
                            REAL_ACCOUNT,
                            symbol,
                            stock.get("name", symbol),
                            mkt_val,
                            stock.get("sector", ""),
                            stock.get("industry", ""),
                            units,
                            avg_cost,
                            _min_lot_size(stock),
                        ),
                    )
                    acct_ver = self._bump_account_version(cur, REAL_ACCOUNT, now)
                    self._emit_event(
                        cur,
                        account=REAL_ACCOUNT,
                        event_type="HOLDING_ADDED",
                        entity_id=sym_upper,
                        account_version=acct_ver,
                        payload={
                            "symbol": symbol,
                            "name": stock.get("name", symbol),
                            "market": mkt_val,
                            "sector": stock.get("sector", ""),
                            "industry": stock.get("industry", ""),
                            "units": units,
                            "avg_cost": avg_cost,
                            "min_lot_size": _min_lot_size(stock),
                            "source": "config_seed",
                        },
                        now=now,
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def list_holdings(self, account: str) -> List[Dict[str, Any]]:
        _validate_account(account)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM holdings WHERE account = ? ORDER BY symbol",
                (account,),
            ).fetchall()
        return [dict(r) for r in rows]

    def account_summary(self, account: str) -> Dict[str, Any]:
        _validate_account(account)
        with self._lock:
            paired_row = self.conn.execute(
                "SELECT value FROM sync_metadata WHERE key = 'desktop_server_id'"
            ).fetchone()
            is_readonly_mirror = bool(paired_row and str(paired_row["value"] or "").strip())
            if not is_readonly_mirror:
                self.settle_due_cash(account=account)
            row = self.conn.execute("SELECT * FROM accounts WHERE account = ?", (account,)).fetchone()
            if not row:
                return {}
            out = dict(row)
            pending = self._pending_cash(account)
            out["available_cash_cny"] = float(out.get("cash_cny", 0) or 0)
            out["t2_pending_cash_cny"] = pending
            out["total_cash_cny"] = out["available_cash_cny"] + pending
            return out

    def settle_due_cash(self, *, account: Optional[str] = None, today: Optional[str] = None) -> float:
        """Release due HK T+2 settlement cash into available cash atomically with sync event."""
        if account is not None:
            _validate_account(account)
        today = today or date.today().isoformat()
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                params: List[Any] = [today]
                where_account = ""
                if account is not None:
                    where_account = " AND account = ?"
                    params.append(account)
                rows = cur.execute(
                    f"""SELECT id, account, symbol, amount_cny FROM cash_settlements
                        WHERE status = 'pending' AND settle_date <= ?{where_account}""",
                    params,
                ).fetchall()
                if not rows:
                    self.conn.rollback()
                    return 0.0
                now = _now()
                released_by_acct: Dict[str, float] = {}
                settled_ids_by_acct: Dict[str, List[int]] = {}
                for row in rows:
                    amount = float(row["amount_cny"] or 0)
                    if amount <= 0:
                        continue
                    claimed = cur.execute(
                        "UPDATE cash_settlements SET status = 'settled', settled_at = ? WHERE id = ? AND status = 'pending'",
                        (now, row["id"]),
                    )
                    if not claimed.rowcount:
                        continue
                    acct = str(row["account"])
                    cur.execute(
                        "UPDATE accounts SET cash_cny = cash_cny + ?, updated_at = ? WHERE account = ?",
                        (amount, now, acct),
                    )
                    released_by_acct[acct] = released_by_acct.get(acct, 0.0) + amount
                    settled_ids_by_acct.setdefault(acct, []).append(int(row["id"]))
                for acct, amt in released_by_acct.items():
                    acct_ver = self._bump_account_version(cur, acct, now)
                    cash_row = cur.execute("SELECT cash_cny FROM accounts WHERE account = ?", (acct,)).fetchone()
                    new_cash = float(cash_row["cash_cny"] if cash_row else 0.0)
                    pending_row = cur.execute(
                        """SELECT COALESCE(SUM(amount_cny), 0) AS total
                           FROM cash_settlements WHERE account = ? AND status = 'pending'""",
                        (acct,),
                    ).fetchone()
                    new_pending = float(pending_row["total"] if pending_row else 0.0)
                    self._emit_event(
                        cur,
                        account=acct,
                        event_type="CASH_SETTLED",
                        entity_id=acct,
                        account_version=acct_ver,
                        payload={
                            "settlement_ids": settled_ids_by_acct.get(acct, []),
                            "released_cny": round(amt, 4),
                            "cash_cny": round(new_cash, 4),
                            "t2_pending_cash_cny": round(new_pending, 4),
                            "settle_date": today,
                        },
                        now=now,
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            released = sum(released_by_acct.values())
            if released and account in (REAL_ACCOUNT, None):
                self.sync_to_config_and_snapshot()
            return released

    def stocks_for_committee_input(self, config: Dict[str, Any], account: str = REAL_ACCOUNT) -> List[Dict[str, Any]]:
        """Merge account units with config metadata for committee analysis."""
        _validate_account(account)
        holdings = {h["symbol"]: h for h in self.list_holdings(account)}
        # position_pct 的分母必须用 total_assets（总可投资规模），不能用
        # initial_equity_cny（= seed equity = cash + 持仓成本）。config 里用户写的
        # position_pct、以及 _seed_units 反推 units 用的都是 total_assets，三者同基准
        # 才能往返一致：_seed_units(pct=20%) → units，再 units*cost/total_assets → 20%。
        # 若用 initial_equity_cny（如 30000 vs total_assets 100000）会把集中度放大
        # 3.3×，委员会 Risk Officer 误判仓位爆表。fallback 到 seed equity 仅兜底。
        summary = self.account_summary(account)
        total_equity = float(config.get("total_assets") or summary.get("initial_equity_cny") or 0)
        out: List[Dict[str, Any]] = []
        for stock in list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or []):
            h = holdings.get(stock.get("symbol", ""))
            merged = dict(stock)
            units = float((h or {}).get("units", 0) or 0)
            avg_cost = float((h or {}).get("avg_cost", stock.get("cost", 0)) or 0)
            # 按成本口径算占比（与 total_assets 的成本口径一致），非现价市值。
            cost_value = units * avg_cost
            merged["units"] = units
            merged["cost"] = avg_cost
            merged["position_pct"] = (cost_value / total_equity * 100.0) if total_equity > 0 else 0.0
            out.append(merged)
        return out

    def apply_user_trade(
        self,
        *,
        symbol: str,
        direction: str,
        units: float,
        price: float,
        trade_date: Optional[str] = None,
        note: str = "",
        decision_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        op_id: Optional[str] = None,
        executed_at: Optional[str] = None,
        source_device: str = "desktop",
        market: Optional[str] = None,
        expected_epoch: Optional[str] = None,
    ) -> ExecutedTrade:
        """Record a user-confirmed real-account trade."""
        return self._apply_trade(
            account=REAL_ACCOUNT,
            symbol=symbol,
            direction=direction,
            units=units,
            price=price,
            trade_date=trade_date,
            source="user_explicit",
            note=note,
            decision_id=decision_id,
            idempotency_key=idempotency_key,
            op_id=op_id,
            executed_at=executed_at,
            source_device=source_device,
            market_hint=market,
            expected_epoch=expected_epoch,
            strict=True,
        )

    def apply_committee_result(
        self,
        result: Dict[str, Any],
        *,
        price: float,
        trade_date: Optional[str] = None,
    ) -> Optional[ExecutedTrade]:
        from core.transaction_cost_portfolio import ACTIVE_MODEL_KEYS

        audit = result.get("portfolio_optimizer") or {}
        if audit.get("model") not in ACTIVE_MODEL_KEYS:
            return self._apply_committee_result(result, price=price, trade_date=trade_date)
        if result.get("execution_blocked"):
            return None
        import portalocker
        from services.ashare_allocation import STATE_PATH, preview_active_decision

        # Serialize plan fills across the monitor and desktop processes. A
        # second caller sees the first fill before it can reuse the same order.
        with portalocker.Lock(str(STATE_PATH)+".lock", timeout=30):
            fresh = preview_active_decision(str(result.get("symbol", "")), account=COMMITTEE_ACCOUNT,
                price_info={**result.get("price_info", {}), "price": price}, ledger=self,
                state_path=STATE_PATH, model_key=audit.get("model"))
            buy = str(result.get("verdict", "")).upper() in {"BUY", "ACCUMULATE"}
            fresh_buy = fresh.get("verdict") in {"BUY", "ACCUMULATE"}
            if (audit.get("account") != COMMITTEE_ACCOUNT
                    or audit.get("plan_revision") != fresh.get("plan_revision") or buy != fresh_buy
                    or fresh.get("units", 0) <= 0):
                return None
            units = min(float(audit.get("units", 0)), float(fresh["units"]))
            result = {**result, "suggested_alloc_cny": units*price*(1 if buy else -1),
                      "portfolio_optimizer": {**fresh, "units": units}}
            return self._apply_committee_result(result, price=price, trade_date=trade_date)

    def _apply_committee_result(
        self,
        result: Dict[str, Any],
        *,
        price: float,
        trade_date: Optional[str] = None,
    ) -> Optional[ExecutedTrade]:
        """Apply committee recommendation to the shadow account if executable."""
        if not result.get("success"):
            return None
        decision_id = str(result.get("decision_id") or "").strip() or None
        idempotency_key = f"committee:{decision_id}" if decision_id else None
        if idempotency_key:
            existing = self._trade_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        verdict = str(result.get("verdict", "")).upper()
        alloc = float(result.get("suggested_alloc_cny", 0) or 0)
        if price <= 0 or abs(alloc) <= 0:
            return None
        trade_date = trade_date or date.today().isoformat()
        if verdict in {"BUY", "ACCUMULATE"}:
            direction = "BUY"
        elif verdict in {"TRIM", "SELL"}:
            direction = "SELL"
        else:
            return None
        symbol = str(result.get("symbol", "")).strip()
        holding = self._get_holding(COMMITTEE_ACCOUNT, symbol)
        lot = int((holding or {}).get("min_lot_size") or 100)
        raw_units = abs(alloc) / price
        units = _round_down_to_lot(raw_units, lot)
        from core.transaction_cost_portfolio import ACTIVE_MODEL_KEYS, enforce_ashare_order_qty
        plan = result.get("portfolio_optimizer") or {}
        if plan.get("model") not in ACTIVE_MODEL_KEYS:
            plan = {}
        if plan:
            units = min(float(plan.get("units", 0) or 0), raw_units+1e-6)
            if direction == "BUY" or not plan.get("allow_odd_lot_exit"):
                units = _round_down_to_lot(units+1e-6, lot)
        if units <= 0:
            return None
        if direction == "BUY":
            cash = float(self.account_summary(COMMITTEE_ACCOUNT).get("cash_cny", 0) or 0)
            units = _round_down_to_lot(min(units, cash / price), lot)
            if plan:
                from core.transaction_cost_portfolio import PARAMETERS
                reserve = float(plan.get("equity_at_creation", 0))*float(plan.get("cash_reserve", .05))
                available = max(0, cash-reserve-PARAMETERS.minimum_fee_cny)
                units = _round_down_to_lot(min(units, available/(price*(1+PARAMETERS.fee_rate+PARAMETERS.slippage_rate))), lot)
            held_now = float((holding or {}).get("units", 0) or 0)
            if symbol.upper().startswith(("688", "689")):
                units = enforce_ashare_order_qty(symbol, 1, int(units), held_now)
                if units <= 0:
                    return None
        else:
            held = float((holding or {}).get("units", 0) or 0)
            sellable = self._sellable_units_for_trade_date(
                account=COMMITTEE_ACCOUNT,
                symbol=symbol,
                trade_date=trade_date,
                current_units=held,
                market=str((holding or {}).get("market") or ""),
            )
            if symbol.upper().startswith(("688", "689")):
                units = enforce_ashare_order_qty(symbol, -1, int(min(units, sellable) + 1e-6), held)
            else:
                units = min(units, sellable) if plan.get("allow_odd_lot_exit") else _round_down_to_lot(min(units, sellable), lot)
        if units <= 0:
            return None
        return self._apply_trade(
            account=COMMITTEE_ACCOUNT,
            symbol=symbol,
            direction=direction,
            units=units,
            price=price,
            trade_date=trade_date,
            source="committee_auto",
            verdict=verdict,
            confidence=float(result.get("confidence", 0) or 0),
            note=f"alloc_cny={alloc:.2f}",
            decision_id=decision_id,
            idempotency_key=idempotency_key,
            strict=False,
        )

    def snapshot_daily_pnl(
        self,
        *,
        prices: Dict[str, float],
        trade_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        trade_date = trade_date or date.today().isoformat()
        rows: List[Dict[str, Any]] = []
        with self._lock:
            self.settle_due_cash(account=None)
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                for account in (REAL_ACCOUNT, COMMITTEE_ACCOUNT):
                    acct_row = cur.execute("SELECT * FROM accounts WHERE account = ?", (account,)).fetchone()
                    cash = float(acct_row["cash_cny"] if acct_row else 0)
                    pending_cash = self._pending_cash(account)
                    initial_equity = float(acct_row["initial_equity_cny"] if acct_row else 0)
                    holdings = [
                        dict(r)
                        for r in cur.execute(
                            "SELECT * FROM holdings WHERE account = ? ORDER BY symbol",
                            (account,),
                        ).fetchall()
                    ]
                    holdings_value = 0.0
                    cost_basis = 0.0
                    used_prices: Dict[str, float] = {}
                    for h in holdings:
                        units = float(h.get("units", 0) or 0)
                        if units <= 0:
                            continue
                        symbol = h["symbol"]
                        price = float(prices.get(symbol) or h.get("avg_cost") or 0)
                        holdings_value += units * price
                        cost_basis += units * float(h.get("avg_cost", 0) or 0)
                        used_prices[symbol] = price
                    total_value = cash + pending_cash + holdings_value
                    prev = cur.execute(
                        """SELECT total_value_cny FROM daily_pnl
                           WHERE account = ? AND trade_date < ?
                           ORDER BY trade_date DESC LIMIT 1""",
                        (account, trade_date),
                    ).fetchone()
                    day_pnl = None if prev is None else total_value - float(prev["total_value_cny"])
                    total_pnl = total_value - initial_equity
                    total_pnl_pct = (total_pnl / initial_equity * 100.0) if initial_equity > 0 else 0.0
                    now = _now()
                    cur.execute(
                        """INSERT OR REPLACE INTO daily_pnl
                           (trade_date, account, total_value_cny, cash_cny, holdings_value_cny,
                            t2_pending_cash_cny, cost_basis_cny, day_pnl_cny, total_pnl_cny, total_pnl_pct,
                            prices_json, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            trade_date, account, total_value, cash, holdings_value, pending_cash,
                            cost_basis, day_pnl, total_pnl, total_pnl_pct,
                            json.dumps(used_prices, ensure_ascii=False, sort_keys=True), now,
                        ),
                    )
                    rows.append({
                        "trade_date": trade_date,
                        "account": account,
                        "total_value_cny": round(total_value, 2),
                        "cash_cny": round(cash, 2),
                        "available_cash_cny": round(cash, 2),
                        "t2_pending_cash_cny": round(pending_cash, 2),
                        "total_cash_cny": round(cash + pending_cash, 2),
                        "holdings_value_cny": round(holdings_value, 2),
                        "day_pnl_cny": None if day_pnl is None else round(day_pnl, 2),
                        "total_pnl_cny": round(total_pnl, 2),
                        "total_pnl_pct": round(total_pnl_pct, 4),
                    })
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return rows

    def list_daily_pnl(self, account: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
        params: List[Any] = []
        where = ""
        if account:
            _validate_account(account)
            where = "WHERE account = ?"
            params.append(account)
        params.append(limit)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM daily_pnl {where} ORDER BY trade_date DESC, account LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def list_trades(self, account: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        params: List[Any] = []
        where = ""
        if account:
            _validate_account(account)
            where = "WHERE account = ?"
            params.append(account)
        params.append(limit)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM trades {where} ORDER BY ts DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def make_decision_id(analysis_id: str, account: str, symbol: str) -> str:
        _validate_account(account)
        raw = f"{analysis_id}|{account}|{str(symbol).strip().upper()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def new_analysis_id(symbol: str, source: str = "committee") -> str:
        """Create one opaque root id shared by the real/shadow evaluations."""
        clean_source = "".join(ch for ch in str(source or "committee").lower() if ch.isalnum() or ch in "-_")
        clean_symbol = str(symbol or "unknown").strip().upper()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        return f"{clean_source or 'committee'}:{clean_symbol}:{stamp}:{uuid.uuid4().hex[:12]}"

    def record_decision(
        self,
        result: Dict[str, Any],
        *,
        account: str,
        analysis_id: str,
        trade_date: Optional[str] = None,
    ) -> str:
        """Persist one account-specific committee decision idempotently."""
        _validate_account(account)
        symbol = str(result.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("decision symbol is required")
        analysis_id = str(analysis_id or "").strip()
        if not analysis_id:
            raise ValueError("analysis_id is required")
        decision_id = str(result.get("decision_id") or "").strip() or self.make_decision_id(
            analysis_id, account, symbol
        )
        now = _now()
        day = trade_date or date.today().isoformat()
        verdict = str(result.get("verdict") or "UNKNOWN").upper()
        with self._lock:
            self.conn.execute(
                """INSERT INTO decisions
                   (decision_id, analysis_id, account, ts, trade_date, symbol, verdict,
                    confidence, suggested_alloc_cny, status, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?)
                   ON CONFLICT(decision_id) DO UPDATE SET
                     verdict = excluded.verdict,
                     confidence = excluded.confidence,
                     suggested_alloc_cny = excluded.suggested_alloc_cny,
                     updated_at = excluded.updated_at""",
                (
                    decision_id,
                    analysis_id,
                    account,
                    now,
                    day,
                    symbol,
                    verdict,
                    float(result.get("confidence", 0) or 0),
                    float(result.get("suggested_alloc_cny", 0) or 0),
                    now,
                ),
            )
            self.conn.commit()
        result["analysis_id"] = analysis_id
        result["decision_id"] = decision_id
        result["decision_account"] = account
        return decision_id

    def record_decision_response(
        self,
        decision_id: str,
        *,
        accepted: bool,
        reason: str = "",
    ) -> bool:
        """Record an explicit real-account accept/reject response (never downgrades executed decisions)."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    """UPDATE decisions
                       SET status = ?, response_reason = ?, updated_at = ?
                       WHERE decision_id = ? AND account = ?
                         AND status != 'executed'""",
                    (
                        "accepted" if accepted else "rejected",
                        reason or None,
                        _now(),
                        decision_id,
                        REAL_ACCOUNT,
                    ),
                )
                self.conn.commit()
                return cur.rowcount == 1
            except Exception:
                self.conn.rollback()
                raise

    def record_decision_outcome(
        self,
        decision_id: str,
        *,
        horizon_days: int,
        return_pct: float,
        benchmark_return_pct: Optional[float] = None,
        hit: Optional[bool] = None,
    ) -> bool:
        """Append one fixed-horizon outcome into the decision's JSON map."""
        if horizon_days <= 0:
            raise ValueError("horizon_days must be positive")
        with self._lock:
            row = self.conn.execute(
                "SELECT outcome_json FROM decisions WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
            if row is None:
                return False
            try:
                outcomes = json.loads(row["outcome_json"] or "{}")
            except Exception:
                outcomes = {}
            outcomes[f"{int(horizon_days)}d"] = {
                "return_pct": round(float(return_pct), 6),
                "benchmark_return_pct": (
                    None if benchmark_return_pct is None else round(float(benchmark_return_pct), 6)
                ),
                "excess_return_pct": (
                    None
                    if benchmark_return_pct is None
                    else round(float(return_pct) - float(benchmark_return_pct), 6)
                ),
                "hit": None if hit is None else bool(hit),
                "evaluated_at": _now(),
            }
            self.conn.execute(
                "UPDATE decisions SET outcome_json = ?, updated_at = ? WHERE decision_id = ?",
                (json.dumps(outcomes, ensure_ascii=False, sort_keys=True), _now(), decision_id),
            )
            self.conn.commit()
            return True

    def list_decisions(
        self,
        account: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        params: List[Any] = []
        where = ""
        if account:
            _validate_account(account)
            where = "WHERE account = ?"
            params.append(account)
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM decisions {where} ORDER BY ts DESC LIMIT ?",
                params,
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["outcomes"] = json.loads(item.pop("outcome_json") or "{}")
            except Exception:
                item["outcomes"] = {}
                item.pop("outcome_json", None)
            out.append(item)
        return out

    def _trade_by_idempotency_key(self, key: str) -> Optional[ExecutedTrade]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM trades WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return self._recorded_trade(row)

    @staticmethod
    def _recorded_trade(row: sqlite3.Row, *, account_version: Optional[int] = None) -> ExecutedTrade:
        keys = set(row.keys())
        return ExecutedTrade(
            account=row["account"],
            symbol=row["symbol"],
            direction=row["direction"],
            units=float(row["units"]),
            price=float(row["price"]),
            cash_delta=float(row["cash_delta"]),
            source=row["source"],
            note=row["note"] or "",
            id=int(row["id"]),
            decision_id=row["decision_id"],
            idempotency_key=row["idempotency_key"],
            op_id=row["op_id"] if "op_id" in keys else None,
            server_trade_id=(
                int(row["server_trade_id"])
                if ("server_trade_id" in keys and row["server_trade_id"] is not None)
                else int(row["id"])
            ),
            executed_at=row["executed_at"] if "executed_at" in keys else None,
            account_version=account_version,
        )

    @staticmethod
    def _canonical_op_hash(op_type: str, account: str, payload: Dict[str, Any]) -> str:
        import math

        def _num(v: Any, digits: int) -> float:
            f = float(v)
            if not math.isfinite(f):
                raise ValueError("数值字段必须为有限数字")
            return round(f, digits)

        kind = str(op_type or "").strip().upper()
        acct = str(account or REAL_ACCOUNT).strip().lower()
        if kind == "RECORD_MANUAL_FILL":
            body = {
                "op_type": "RECORD_MANUAL_FILL",
                "account": acct,
                "symbol": str(payload.get("symbol") or "").strip().upper(),
                "direction": str(payload.get("direction") or "").strip().upper(),
                "market": str(payload.get("market") or "").strip().lower(),
                "units": _num(payload.get("units") or 0.0, 6),
                "price": _num(payload.get("price") or 0.0, 6),
                "trade_date": str(payload.get("trade_date") or "").strip()[:10],
                "executed_at": str(payload.get("executed_at") or "").strip(),
                "note": str(payload.get("note") or ""),
                "decision_id": str(payload.get("decision_id") or "").strip(),
                "idempotency_key": str(payload.get("idempotency_key") or "").strip(),
            }
        elif kind in {"ADD_WATCHLIST", "ADD_HOLDING"}:
            sym_u = str(payload.get("symbol") or "").strip().upper()
            body = {
                "op_type": "ADD_HOLDING",
                "account": acct,
                "symbol": sym_u,
                "name": str(payload.get("name") or sym_u),
                "market": "hk" if _is_hk_market(sym_u, str(payload.get("market") or "")) else (str(payload.get("market") or "a").strip().lower() or "a"),
                "sector": str(payload.get("sector") or ""),
                "industry": str(payload.get("industry") or payload.get("sector") or ""),
                "units": _num(payload.get("units") or 0.0, 6),
                "cost": _num(payload.get("cost") or 0.0, 6),
                "min_lot_size": int(payload.get("min_lot_size") or (200 if sym_u.startswith("688") else 100)),
            }
        elif kind in {"DELETE_WATCHLIST", "DELETE_HOLDING"}:
            body = {
                "op_type": "DELETE_HOLDING",
                "account": acct,
                "symbol": str(payload.get("symbol") or "").strip().upper(),
            }
        elif kind == "CORRECT_CASH":
            cash_raw = payload.get("cash_cny") if "cash_cny" in payload else payload.get("cash")
            t2_raw = payload.get("t2_pending_cash_cny") if "t2_pending_cash_cny" in payload else payload.get("t2_pending")
            body = {
                "op_type": "CORRECT_CASH",
                "account": acct,
                "cash": _num(cash_raw, 4),
                "t2_pending": _num(t2_raw, 4) if t2_raw is not None else None,
            }
        elif kind == "RELEASE_T2_CASH":
            body = {"op_type": "RELEASE_T2_CASH", "account": acct}
        else:
            raise ValueError(f"unsupported op_type: {kind}")
        return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _check_expected_epoch_in_tx(self, cur: sqlite3.Cursor, expected_epoch: Optional[str]) -> str:
        _, cur_epoch = self._ensure_sync_metadata(cur)
        if expected_epoch is not None and str(expected_epoch) != str(cur_epoch):
            raise ValueError(f"ledger_epoch_mismatch:{cur_epoch}")
        return cur_epoch

    def _apply_trade(
        self,
        *,
        account: str,
        symbol: str,
        direction: str,
        units: float,
        price: float,
        trade_date: Optional[str],
        source: str,
        verdict: Optional[str] = None,
        confidence: Optional[float] = None,
        note: str = "",
        decision_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        op_id: Optional[str] = None,
        executed_at: Optional[str] = None,
        source_device: str = "desktop",
        market_hint: Optional[str] = None,
        expected_epoch: Optional[str] = None,
        strict: bool,
    ) -> ExecutedTrade:
        _validate_account(account)
        symbol = str(symbol or "").strip().upper()
        direction = direction.upper()
        if direction not in {"BUY", "SELL"}:
            raise ValueError("direction must be BUY or SELL")
        if units <= 0 or price <= 0:
            raise ValueError("units and price must be positive")
        requested_date = trade_date
        trade_date = (trade_date or date.today().isoformat())[:10]
        decision_id = str(decision_id or "").strip() or None
        op_id = str(op_id or "").strip() or None
        idempotency_key = str(idempotency_key or "").strip() or None
        if account == REAL_ACCOUNT and decision_id and not idempotency_key:
            idempotency_key = f"real:{decision_id}"
        elif not idempotency_key and op_id:
            idempotency_key = f"{account}:op:{op_id}"
        req_hash = self._canonical_op_hash(
            "RECORD_MANUAL_FILL",
            account,
            {
                "symbol": symbol,
                "direction": direction,
                "market": str(market_hint or "").strip().lower(),
                "units": units,
                "price": price,
                "trade_date": requested_date or "",
                "executed_at": executed_at or "",
                "note": note or "",
                "decision_id": decision_id or "",
                "idempotency_key": idempotency_key or "",
            },
        )

        with self._lock:
            self.settle_due_cash(account=account)
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur_epoch = self._check_expected_epoch_in_tx(cur, expected_epoch)
                cur.execute(
                    "DELETE FROM sync_operations WHERE op_id = ? AND (status != 'APPLIED' OR (TRIM(COALESCE(ledger_epoch, '')) != '' AND TRIM(ledger_epoch) != ?))",
                    (op_id or "", cur_epoch),
                )
                if op_id:
                    prior_op = cur.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    if prior_op is not None:
                        if str(prior_op["request_hash"]) != req_hash:
                            raise TradeConflict("同一 op_id 携带了不一致的成交内容，拒绝重复记账")
                        existing_trade = cur.execute(
                            "SELECT * FROM trades WHERE op_id = ? OR idempotency_key = ? LIMIT 1",
                            (op_id, idempotency_key),
                        ).fetchone()
                        self.conn.commit()
                        if existing_trade is not None:
                            return self._recorded_trade(existing_trade)
                        saved = json.loads(prior_op["result_json"])
                        return ExecutedTrade(**saved)

                if idempotency_key or decision_id:
                    # BEGIN IMMEDIATE makes the lookup and insertion one operation,
                    # even across desktop/API connections and legacy key formats.
                    matches = cur.execute(
                        """SELECT * FROM trades WHERE idempotency_key = ?
                           OR (account = ? AND decision_id = ?) LIMIT 2""",
                        (idempotency_key, account, decision_id),
                    ).fetchall()
                    if matches:
                        existing = matches[0]
                        if (len(matches) != 1 or existing["account"] != account
                                or existing["decision_id"] != decision_id
                                or existing["symbol"] != symbol or existing["direction"] != direction
                                or str(existing["note"] or "") != str(note or "")
                                or (executed_at and str(existing["executed_at"] or "") != str(executed_at))
                                or (account == REAL_ACCOUNT and
                                    (existing["units"] != units or existing["price"] != price
                                     or (requested_date and existing["trade_date"] != requested_date)))):
                            raise TradeConflict("该决策或请求已记账，成交信息不一致；请核对原成交，未重复入账")
                        recorded = self._recorded_trade(existing)
                        if op_id:
                            acct_ver_row = cur.execute(
                                "SELECT version FROM accounts WHERE account = ?",
                                (account,),
                            ).fetchone()
                            cur_ver = int(acct_ver_row["version"] if acct_ver_row else 1)
                            recorded.account_version = cur_ver
                            ev_row = cur.execute(
                                """SELECT MAX(seq) AS s FROM sync_events
                                   WHERE account = ? AND event_type = 'TRADE_RECORDED' AND entity_id = ?""",
                                (account, str(existing["id"])),
                            ).fetchone()
                            ev_seq_val = int(ev_row["s"]) if ev_row and ev_row["s"] else None
                            cur.execute(
                                """INSERT OR IGNORE INTO sync_operations
                                   (op_id, device_id, request_hash, status, result_json,
                                    first_event_seq, last_event_seq, processed_at, ledger_epoch)
                                   VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                                (
                                    op_id,
                                    source_device,
                                    req_hash,
                                    json.dumps(recorded.__dict__, ensure_ascii=False, sort_keys=True),
                                    ev_seq_val,
                                    ev_seq_val,
                                    _now(),
                                    cur_epoch,
                                ),
                            )
                        self.conn.commit()
                        if account == REAL_ACCOUNT:
                            self.sync_to_config_and_snapshot()
                        return recorded

                if decision_id:
                    dec_row = cur.execute(
                        "SELECT account, symbol, verdict FROM decisions WHERE decision_id = ?",
                        (decision_id,),
                    ).fetchone()
                    if dec_row is not None:
                        dec_sym = str(dec_row["symbol"] or "").strip().upper()
                        dec_verdict = str(dec_row["verdict"] or "").upper()
                        if dec_row["account"] != account or dec_sym != symbol:
                            raise TradeConflict("决策编号与账户或标的不一致，拒绝入账")
                        if dec_verdict in {"BUY", "ACCUMULATE"} and direction != "BUY":
                            raise TradeConflict("决策方向为买入，与当前卖出请求冲突")
                        if dec_verdict in {"SELL", "TRIM"} and direction != "SELL":
                            raise TradeConflict("决策方向为卖出，与当前买入请求冲突")

                if strict and requested_date:
                    later_row = cur.execute(
                        """SELECT trade_date FROM trades
                           WHERE account = ? AND UPPER(symbol) = ? AND trade_date > ?
                           ORDER BY trade_date DESC LIMIT 1""",
                        (account, symbol, trade_date),
                    ).fetchone()
                    if later_row is not None:
                        raise ValueError(
                            f"禁止乱序跨日补录: 账本已存在 {symbol} 于 {later_row['trade_date']} 的成交，"
                            f"不可直接按实时持仓录入 {trade_date} 的历史成交"
                        )

                holding = cur.execute(
                    "SELECT * FROM holdings WHERE account = ? AND symbol = ?",
                    (account, symbol),
                ).fetchone()
                holding_dict = dict(holding) if holding else None
                hint_mkt = str(market_hint or "").strip().lower()
                inferred_mkt = "hk" if _is_hk_market(symbol, hint_mkt) else (hint_mkt or "a")
                default_lot = 100
                if holding_dict is None:
                    if direction == "SELL":
                        raise ValueError(f"{account} has no holding for {symbol}")
                    holding_dict = {
                        "account": account,
                        "symbol": symbol,
                        "name": symbol,
                        "market": inferred_mkt,
                        "sector": "",
                        "industry": "",
                        "units": 0.0,
                        "avg_cost": price,
                        "cost_currency": "CNY",
                        "min_lot_size": default_lot,
                    }
                    cur.execute(
                        """INSERT INTO holdings
                           (account, symbol, name, market, sector, industry, units, avg_cost,
                            cost_currency, min_lot_size, version)
                           VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'CNY', ?, 1)""",
                        (account, symbol, symbol, inferred_mkt, "", "", price, default_lot),
                    )
                cur.execute(
                    "DELETE FROM deleted_holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                )
                current_units = float(holding_dict.get("units", 0) or 0)
                current_avg = float(holding_dict.get("avg_cost", 0) or 0)
                market = str(holding_dict.get("market") or "").strip().lower() or inferred_mkt
                account_row = cur.execute(
                    "SELECT cash_cny FROM accounts WHERE account = ?",
                    (account,),
                ).fetchone()
                cash = float(account_row["cash_cny"] if account_row else 0)
                pending_settlement: Optional[tuple[float, str]] = None
                if direction == "BUY":
                    cost = units * price
                    if cost > cash + 1e-6:
                        if strict:
                            raise ValueError(f"insufficient cash: need {cost:.2f}, have {cash:.2f}")
                        units = cash / price
                        cost = units * price
                    new_units = current_units + units
                    new_avg = ((current_avg * current_units) + cost) / new_units if new_units > 0 else price
                    cash_delta = -cost
                else:
                    if units > current_units + 1e-6:
                        if strict:
                            raise ValueError(f"insufficient holding: sell {units}, have {current_units}")
                        units = current_units
                    sellable_units = self._sellable_units_for_trade_date(
                        account=account,
                        symbol=symbol,
                        trade_date=trade_date,
                        current_units=current_units,
                        market=market,
                    )
                    if units > sellable_units + 1e-6:
                        if strict:
                            raise ValueError(
                                f"A股T+1限制: {symbol} 今日可卖 {sellable_units:.0f} 股，"
                                f"本次尝试卖出 {units:.0f} 股"
                            )
                        units = sellable_units
                    if units <= 1e-6:
                        raise ValueError(f"A股T+1限制: {symbol} 今日无可卖股数")
                    new_units = max(0.0, current_units - units)
                    new_avg = current_avg
                    proceeds = units * price
                    if _is_hk_market(symbol, market):
                        cash_delta = 0.0
                        settle_date = _settlement_date(trade_date, sessions=2, calendar_code="XHKG")
                        note = _append_note(note, f"hk_t2_pending_cny={proceeds:.2f};settle_date={settle_date}")
                        pending_settlement = (proceeds, settle_date)
                    else:
                        cash_delta = proceeds
                new_cash = cash + cash_delta
                now = _now()
                exec_stamp = executed_at or now
                cur.execute(
                    """UPDATE holdings
                       SET units = ?, avg_cost = ?, version = COALESCE(version, 1) + 1
                       WHERE account = ? AND symbol = ?""",
                    (new_units, new_avg, account, symbol),
                )
                cur.execute(
                    "UPDATE accounts SET cash_cny = ?, updated_at = ? WHERE account = ?",
                    (new_cash, now, account),
                )
                acct_ver = self._bump_account_version(cur, account, now)
                cur.execute(
                    """INSERT INTO trades
                       (ts, trade_date, account, symbol, direction, units, price, cash_delta,
                        source, verdict, confidence, note, decision_id, idempotency_key,
                        server_trade_id, op_id, executed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                    (
                        now, trade_date, account, symbol, direction, units, price, cash_delta,
                        source, verdict, confidence, note, decision_id, idempotency_key,
                        op_id, exec_stamp,
                    ),
                )
                trade_id = int(cur.lastrowid)
                cur.execute(
                    "UPDATE trades SET server_trade_id = ? WHERE id = ?",
                    (trade_id, trade_id),
                )
                settlement_id: Optional[int] = None
                if pending_settlement is not None:
                    proceeds_val, settle_date_val = pending_settlement
                    cur.execute(
                        """INSERT INTO cash_settlements
                           (account, symbol, amount_cny, trade_date, settle_date, source, status, created_at, trade_id)
                           VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                        (account, symbol, proceeds_val, trade_date, settle_date_val, source, now, trade_id),
                    )
                    settlement_id = int(cur.lastrowid)
                if decision_id:
                    cur.execute(
                        """UPDATE decisions
                           SET status = 'executed', executed_trade_id = ?, updated_at = ?
                           WHERE decision_id = ? AND account = ?""",
                        (trade_id, now, decision_id, account),
                    )
                t2_now = self._pending_cash(account)
                ev_seq = self._emit_event(
                    cur,
                    account=account,
                    event_type="TRADE_RECORDED",
                    entity_id=str(trade_id),
                    account_version=acct_ver,
                    payload={
                        "trade_id": trade_id,
                        "server_trade_id": trade_id,
                        "op_id": op_id,
                        "symbol": symbol,
                        "market": market,
                        "direction": direction,
                        "units": units,
                        "price": price,
                        "cash_delta": cash_delta,
                        "trade_date": trade_date,
                        "executed_at": exec_stamp,
                        "source": source,
                        "note": note,
                        "decision_id": decision_id,
                        "idempotency_key": idempotency_key,
                        "new_units": new_units,
                        "new_avg_cost": new_avg,
                        "new_cash_cny": new_cash,
                        "t2_pending_cash_cny": t2_now,
                        "settlement_id": settlement_id,
                        "settle_date": pending_settlement[1] if pending_settlement else None,
                    },
                    op_id=op_id,
                    source_device=source_device,
                    now=now,
                )
                trade_obj = ExecutedTrade(
                    account=account,
                    symbol=symbol,
                    direction=direction,
                    units=units,
                    price=price,
                    cash_delta=cash_delta,
                    source=source,
                    note=note,
                    id=trade_id,
                    decision_id=decision_id,
                    idempotency_key=idempotency_key,
                    op_id=op_id,
                    server_trade_id=trade_id,
                    executed_at=exec_stamp,
                    account_version=acct_ver,
                )
                if op_id:
                    cur.execute(
                        """INSERT INTO sync_operations
                           (op_id, device_id, request_hash, status, result_json,
                            first_event_seq, last_event_seq, processed_at, ledger_epoch)
                           VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                        (
                            op_id,
                            source_device,
                            req_hash,
                            json.dumps(trade_obj.__dict__, ensure_ascii=False, sort_keys=True),
                            ev_seq,
                            ev_seq,
                            now,
                            cur_epoch,
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        if account == REAL_ACCOUNT:
            self.sync_to_config_and_snapshot()
        return trade_obj

    def _pending_cash(self, account: str) -> float:
        row = self.conn.execute(
            """SELECT COALESCE(SUM(amount_cny), 0) AS amount
               FROM cash_settlements
               WHERE account = ? AND status = 'pending'""",
            (account,),
        ).fetchone()
        return float(row["amount"] if row else 0)

    def _repair_legacy_unsettled_hk_sells(self, cur: sqlite3.Cursor) -> None:
        today = date.today().isoformat()
        rows = cur.execute(
            """SELECT id, account, symbol, trade_date, cash_delta, source
               FROM trades
               WHERE direction = 'SELL' AND cash_delta > 0""",
        ).fetchall()
        for row in rows:
            symbol = str(row["symbol"] or "")
            if not _is_hk_market(symbol, ""):
                continue
            amount = float(row["cash_delta"] or 0)
            settle_date = _settlement_date(str(row["trade_date"]), sessions=2, calendar_code="XHKG")
            if settle_date <= today:
                continue
            exists = cur.execute(
                """SELECT 1 FROM cash_settlements
                   WHERE account = ? AND symbol = ? AND trade_date = ?
                     AND ABS(amount_cny - ?) < 0.01
                   LIMIT 1""",
                (row["account"], symbol, row["trade_date"], amount),
            ).fetchone()
            if exists:
                continue
            now = _now()
            cur.execute(
                """INSERT INTO cash_settlements
                   (account, symbol, amount_cny, trade_date, settle_date, source, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    row["account"],
                    symbol,
                    amount,
                    row["trade_date"],
                    settle_date,
                    f"legacy_hk_t2_repair:{row['source'] or 'unknown'}",
                    now,
                ),
            )
            cur.execute(
                "UPDATE accounts SET cash_cny = cash_cny - ?, updated_at = ? WHERE account = ?",
                (amount, now, row["account"]),
            )

    def _get_holding(self, account: str, symbol: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM holdings WHERE account = ? AND symbol = ?",
            (account, symbol),
        ).fetchone()
        return dict(row) if row else None

    def _same_day_buy_units(self, *, account: str, symbol: str, trade_date: str) -> float:
        row = self.conn.execute(
            """SELECT COALESCE(SUM(units), 0) AS units
               FROM trades
               WHERE account = ? AND UPPER(symbol) = ? AND direction = 'BUY'
                 AND trade_date = ?""",
            (account, symbol.upper(), trade_date[:10]),
        ).fetchone()
        return float(row["units"] if row else 0.0)

    def _sellable_units_for_trade_date(
        self,
        *,
        account: str,
        symbol: str,
        trade_date: str,
        current_units: float,
        market: str,
    ) -> float:
        if not _is_a_share_market(symbol, market):
            return max(0.0, current_units)
        same_day_buy_units = self._same_day_buy_units(
            account=account,
            symbol=symbol,
            trade_date=trade_date,
        )
        return max(0.0, current_units - same_day_buy_units)

    def _has_accounts(self) -> bool:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()
        return bool(row and row["n"] >= 2)

    def add_holding(
        self,
        account: str,
        symbol: str,
        name: str,
        market: str,
        sector: str,
        industry: str,
        units: float,
        cost: float,
        min_lot_size: int = 100,
        *,
        op_id: Optional[str] = None,
        source_device: str = "desktop",
        expected_epoch: Optional[str] = None,
    ) -> bool:
        _validate_account(account)
        symbol = symbol.strip().upper()
        mkt_norm = "hk" if _is_hk_market(symbol, market) else (str(market or "a").strip().lower() or "a")
        with self._lock:
            now = _now()
            op_id_clean = str(op_id or "").strip() or None
            req_hash = self._canonical_op_hash(
                "ADD_HOLDING",
                account,
                {
                    "symbol": symbol,
                    "name": name,
                    "market": mkt_norm,
                    "sector": sector,
                    "industry": industry,
                    "units": units,
                    "cost": cost,
                    "min_lot_size": min_lot_size,
                },
            )
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur_epoch = self._check_expected_epoch_in_tx(cur, expected_epoch)
                if op_id_clean:
                    cur.execute(
                        "DELETE FROM sync_operations WHERE op_id = ? AND TRIM(COALESCE(ledger_epoch, '')) != '' AND TRIM(ledger_epoch) != ?",
                        (op_id_clean, cur_epoch),
                    )
                    prior = cur.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id_clean,),
                    ).fetchone()
                    if prior is not None:
                        if str(prior["request_hash"]) != req_hash:
                            raise TradeConflict("同一 op_id 携带了不一致的新增标的内容")
                        self.conn.commit()
                        saved = json.loads(prior["result_json"])
                        return bool(saved.get("added", True))
                existing = cur.execute(
                    "SELECT 1 FROM holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                ).fetchone()
                if existing:
                    if op_id_clean:
                        acct_row = cur.execute(
                            "SELECT version FROM accounts WHERE account = ?",
                            (account,),
                        ).fetchone()
                        cur_ver = int(acct_row["version"] if acct_row else 1)
                        cur.execute(
                            """INSERT INTO sync_operations
                               (op_id, device_id, request_hash, status, result_json,
                                first_event_seq, last_event_seq, processed_at, ledger_epoch)
                               VALUES (?, ?, ?, 'APPLIED', ?, NULL, NULL, ?, ?)""",
                            (
                                op_id_clean,
                                source_device,
                                req_hash,
                                json.dumps({"added": False, "account_version": cur_ver}, sort_keys=True),
                                now,
                                cur_epoch,
                            ),
                        )
                        self.conn.commit()
                    else:
                        self.conn.rollback()
                    return False
                cur.execute(
                    "DELETE FROM deleted_holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                )
                cur.execute(
                    """INSERT INTO holdings
                       (account, symbol, name, market, sector, industry, units, avg_cost,
                        cost_currency, min_lot_size, version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, 1)""",
                    (account, symbol, name, mkt_norm, sector, industry, units, cost, min_lot_size),
                )
                acct_ver = self._bump_account_version(cur, account, now)
                ev_seq = self._emit_event(
                    cur,
                    account=account,
                    event_type="HOLDING_ADDED",
                    entity_id=symbol,
                    account_version=acct_ver,
                    payload={
                        "symbol": symbol,
                        "name": name,
                        "market": mkt_norm,
                        "sector": sector,
                        "industry": industry,
                        "units": float(units),
                        "avg_cost": float(cost),
                        "min_lot_size": int(min_lot_size),
                    },
                    op_id=op_id_clean,
                    source_device=source_device,
                    now=now,
                )
                if op_id_clean:
                    cur.execute(
                        """INSERT INTO sync_operations
                           (op_id, device_id, request_hash, status, result_json,
                            first_event_seq, last_event_seq, processed_at, ledger_epoch)
                           VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                        (
                            op_id_clean,
                            source_device,
                            req_hash,
                            json.dumps({"added": True, "account_version": acct_ver, "server_seq": ev_seq}, sort_keys=True),
                            ev_seq,
                            ev_seq,
                            now,
                            cur_epoch,
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            if account == REAL_ACCOUNT:
                self.sync_to_config_and_snapshot()
            if self._external_sync_enabled:
                trigger_background_backfill([symbol])
            return True

    def update_holding(
        self,
        account: str,
        symbol: str,
        units: float,
        cost: float,
        is_tracking_only: bool = False,
        *,
        expected_version: Optional[int] = None,
        op_id: Optional[str] = None,
        source_device: str = "desktop",
    ) -> bool:
        _validate_account(account)
        symbol = symbol.strip().upper()
        if is_tracking_only:
            units = 0.0
            cost = 0.0
        with self._lock:
            now = _now()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                existing = cur.execute(
                    "SELECT version, units, avg_cost FROM holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                ).fetchone()
                if not existing:
                    self.conn.rollback()
                    return False
                cur_h_ver = int(existing["version"] or 1)
                if expected_version is not None and cur_h_ver != int(expected_version):
                    raise TradeConflict(f"{symbol} 持仓版本已变更 ({cur_h_ver} != {expected_version})，请刷新后重试")
                cur.execute(
                    """UPDATE holdings
                       SET units = ?, avg_cost = ?, version = COALESCE(version, 1) + 1
                       WHERE account = ? AND UPPER(symbol) = ?""",
                    (units, cost, account, symbol),
                )
                acct_ver = self._bump_account_version(cur, account, now)
                self._emit_event(
                    cur,
                    account=account,
                    event_type="HOLDING_UPDATED",
                    entity_id=symbol,
                    account_version=acct_ver,
                    payload={
                        "symbol": symbol,
                        "units": float(units),
                        "avg_cost": float(cost),
                        "is_tracking_only": bool(is_tracking_only),
                        "holding_version": cur_h_ver + 1,
                    },
                    op_id=op_id,
                    source_device=source_device,
                    now=now,
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            if account == REAL_ACCOUNT:
                self.sync_to_config_and_snapshot()
            return True

    def delete_holding(
        self,
        account: str,
        symbol: str,
        *,
        expected_version: Optional[int] = None,
        expected_account_version: Optional[int] = None,
        allow_nonzero: bool = False,
        op_id: Optional[str] = None,
        source_device: str = "desktop",
        expected_epoch: Optional[str] = None,
    ) -> bool:
        _validate_account(account)
        symbol = symbol.strip().upper()
        op_id_clean = str(op_id or "").strip() or None
        req_hash = self._canonical_op_hash("DELETE_HOLDING", account, {"symbol": symbol})
        with self._lock:
            now = _now()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur_epoch = self._check_expected_epoch_in_tx(cur, expected_epoch)
                if op_id_clean:
                    cur.execute(
                        "DELETE FROM sync_operations WHERE op_id = ? AND TRIM(COALESCE(ledger_epoch, '')) != '' AND TRIM(ledger_epoch) != ?",
                        (op_id_clean, cur_epoch),
                    )
                    prior = cur.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id_clean,),
                    ).fetchone()
                    if prior is not None:
                        if str(prior["request_hash"]) != req_hash:
                            raise TradeConflict("同一 op_id 携带了不一致的删除标的内容")
                        self.conn.commit()
                        saved = json.loads(prior["result_json"])
                        return bool(saved.get("deleted", False))
                acct_row = cur.execute(
                    "SELECT version FROM accounts WHERE account = ?",
                    (account,),
                ).fetchone()
                cur_acct_ver = int(acct_row["version"] if acct_row else 1)
                if expected_account_version is not None and cur_acct_ver != int(expected_account_version):
                    raise TradeConflict(f"账户版本已变更 ({cur_acct_ver} != {expected_account_version})，请先刷新后删除")
                existing = cur.execute(
                    "SELECT units, version FROM holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                ).fetchone()
                if not existing:
                    if op_id_clean:
                        cur.execute(
                            """INSERT INTO sync_operations
                               (op_id, device_id, request_hash, status, result_json,
                                first_event_seq, last_event_seq, processed_at, ledger_epoch)
                               VALUES (?, ?, ?, 'APPLIED', ?, NULL, NULL, ?, ?)""",
                            (
                                op_id_clean,
                                source_device,
                                req_hash,
                                json.dumps({"deleted": False, "account_version": cur_acct_ver}, sort_keys=True),
                                now,
                                cur_epoch,
                            ),
                        )
                        self.conn.commit()
                    else:
                        self.conn.rollback()
                    return False
                cur_units = float(existing["units"] or 0.0)
                cur_h_ver = int(existing["version"] or 1)
                if not allow_nonzero and cur_units > 1e-6:
                    raise ValueError(f"{symbol} 当前持有 {cur_units:.0f} 股，不能删除持仓标的")
                if expected_version is not None and cur_h_ver != int(expected_version):
                    raise TradeConflict(f"{symbol} 持仓版本已变更 ({cur_h_ver} != {expected_version})，请刷新后重试")
                cur.execute(
                    "DELETE FROM holdings WHERE account = ? AND UPPER(symbol) = ?",
                    (account, symbol),
                )
                cur.execute(
                    "INSERT OR REPLACE INTO deleted_holdings (account, symbol, deleted_at) VALUES (?, ?, ?)",
                    (account, symbol, now),
                )
                acct_ver = self._bump_account_version(cur, account, now)
                ev_seq = self._emit_event(
                    cur,
                    account=account,
                    event_type="HOLDING_DELETED",
                    entity_id=symbol,
                    account_version=acct_ver,
                    payload={"symbol": symbol},
                    op_id=op_id_clean,
                    source_device=source_device,
                    now=now,
                )
                if op_id_clean:
                    cur.execute(
                        """INSERT INTO sync_operations
                           (op_id, device_id, request_hash, status, result_json,
                            first_event_seq, last_event_seq, processed_at, ledger_epoch)
                           VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                        (
                            op_id_clean,
                            source_device,
                            req_hash,
                            json.dumps({"deleted": True, "account_version": acct_ver, "server_seq": ev_seq}, sort_keys=True),
                            ev_seq,
                            ev_seq,
                            now,
                            cur_epoch,
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            if account == REAL_ACCOUNT:
                self.sync_to_config_and_snapshot()
            return True

    def correct_cash(
        self,
        account: str,
        cash: float,
        t2_pending: Optional[float] = None,
        *,
        expected_version: Optional[int] = None,
        op_id: Optional[str] = None,
        source_device: str = "desktop",
        expected_epoch: Optional[str] = None,
    ) -> None:
        """Directly correct available cash and optionally adjust T+2 pending cash without wiping valid due dates."""
        _validate_account(account)
        if float(cash) < 0:
            raise ValueError("cash cannot be negative")
        if t2_pending is not None and float(t2_pending) < 0:
            raise ValueError("t2_pending cannot be negative")
        op_id_clean = str(op_id or "").strip() or None
        req_hash = self._canonical_op_hash(
            "CORRECT_CASH",
            account,
            {"cash": cash, "t2_pending": t2_pending},
        )
        with self._lock:
            now = _now()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur_epoch = self._check_expected_epoch_in_tx(cur, expected_epoch)
                if op_id_clean:
                    cur.execute(
                        "DELETE FROM sync_operations WHERE op_id = ? AND TRIM(COALESCE(ledger_epoch, '')) != '' AND TRIM(ledger_epoch) != ?",
                        (op_id_clean, cur_epoch),
                    )
                    prior = cur.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id_clean,),
                    ).fetchone()
                    if prior is not None:
                        if str(prior["request_hash"]) != req_hash:
                            raise TradeConflict("同一 op_id 携带了不一致的资金修正内容")
                        self.conn.commit()
                        return
                acct_row = cur.execute(
                    "SELECT version, cash_cny FROM accounts WHERE account = ?",
                    (account,),
                ).fetchone()
                if acct_row is None:
                    raise ValueError(f"account {account} does not exist")
                cur_ver = int(acct_row["version"] or 1)
                if expected_version is not None and cur_ver != int(expected_version):
                    raise TradeConflict(f"账户版本已变更 ({cur_ver} != {expected_version})，请先刷新资金")
                cur.execute(
                    "UPDATE accounts SET cash_cny = ?, updated_at = ? WHERE account = ?",
                    (float(cash), now, account),
                )
                if t2_pending is not None:
                    target_t2 = float(t2_pending)
                    cur_pending_rows = cur.execute(
                        """SELECT id, amount_cny FROM cash_settlements
                           WHERE account = ? AND status = 'pending'
                           ORDER BY settle_date ASC, id ASC""",
                        (account,),
                    ).fetchall()
                    cur_pending_total = sum(float(r["amount_cny"] or 0.0) for r in cur_pending_rows)
                    diff = target_t2 - cur_pending_total
                    if abs(diff) >= 0.01:
                        today = date.today().isoformat()
                        if target_t2 <= 1e-6:
                            cur.execute(
                                "UPDATE cash_settlements SET status = 'cleared', settled_at = ? WHERE account = ? AND status = 'pending'",
                                (now, account),
                            )
                        elif diff > 0:
                            settle_date = _settlement_date(today, sessions=2, calendar_code="XHKG")
                            cur.execute(
                                """INSERT INTO cash_settlements
                                   (account, symbol, amount_cny, trade_date, settle_date, source, status, created_at)
                                   VALUES (?, 'CASH_CORRECTION', ?, ?, ?, 'cash_correction', 'pending', ?)""",
                                (account, round(diff, 4), today, settle_date, now),
                            )
                        else:
                            # Trim only the reduced amount from newest pending settlements while preserving earlier dates.
                            to_reduce = -diff
                            for r in reversed(cur_pending_rows):
                                if to_reduce <= 1e-6:
                                    break
                                amt = float(r["amount_cny"] or 0.0)
                                if amt <= to_reduce + 1e-6:
                                    cur.execute(
                                        "UPDATE cash_settlements SET status = 'cleared', settled_at = ? WHERE id = ?",
                                        (now, r["id"]),
                                    )
                                    to_reduce -= amt
                                else:
                                    cur.execute(
                                        "UPDATE cash_settlements SET amount_cny = ? WHERE id = ?",
                                        (round(amt - to_reduce, 4), r["id"]),
                                    )
                                    to_reduce = 0.0
                final_pending = self._pending_cash(account)
                acct_ver = self._bump_account_version(cur, account, now)
                ev_seq = self._emit_event(
                    cur,
                    account=account,
                    event_type="CASH_CORRECTED",
                    entity_id=account,
                    account_version=acct_ver,
                    payload={
                        "cash_cny": float(cash),
                        "t2_pending_cash_cny": round(final_pending, 4),
                    },
                    op_id=op_id_clean,
                    source_device=source_device,
                    now=now,
                )
                if op_id_clean:
                    cur.execute(
                        """INSERT INTO sync_operations
                           (op_id, device_id, request_hash, status, result_json,
                            first_event_seq, last_event_seq, processed_at, ledger_epoch)
                           VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                        (
                            op_id_clean,
                            source_device,
                            req_hash,
                            json.dumps(
                                {
                                    "cash_cny": round(float(cash), 4),
                                    "t2_pending_cash_cny": round(final_pending, 4),
                                    "account_version": acct_ver,
                                    "server_seq": ev_seq,
                                },
                                sort_keys=True,
                            ),
                            ev_seq,
                            ev_seq,
                            now,
                            cur_epoch,
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            if account == REAL_ACCOUNT:
                self.sync_to_config_and_snapshot()

    def release_pending_t2_cash(
        self,
        account: str = REAL_ACCOUNT,
        *,
        expected_version: Optional[int] = None,
        op_id: Optional[str] = None,
        source_device: str = "desktop",
        expected_epoch: Optional[str] = None,
    ) -> float:
        """Explicitly release all pending T+2 settlement cash into available cash atomically."""
        _validate_account(account)
        op_id_clean = str(op_id or "").strip() or None
        req_hash = self._canonical_op_hash("RELEASE_T2_CASH", account, {})
        with self._lock:
            now = _now()
            today = date.today().isoformat()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur_epoch = self._check_expected_epoch_in_tx(cur, expected_epoch)
                if op_id_clean:
                    cur.execute(
                        "DELETE FROM sync_operations WHERE op_id = ? AND TRIM(COALESCE(ledger_epoch, '')) != '' AND TRIM(ledger_epoch) != ?",
                        (op_id_clean, cur_epoch),
                    )
                    prior = cur.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id_clean,),
                    ).fetchone()
                    if prior is not None:
                        if str(prior["request_hash"]) != req_hash:
                            raise TradeConflict("同一 op_id 携带了不一致的 T+2 释放请求")
                        self.conn.commit()
                        saved = json.loads(prior["result_json"])
                        return float(saved.get("released_cny") or 0.0)
                acct_row = cur.execute(
                    "SELECT version, cash_cny FROM accounts WHERE account = ?",
                    (account,),
                ).fetchone()
                if acct_row is None:
                    raise ValueError(f"account {account} does not exist")
                cur_ver = int(acct_row["version"] or 1)
                if expected_version is not None and cur_ver != int(expected_version):
                    raise TradeConflict(f"账户版本已变更 ({cur_ver} != {expected_version})，请先刷新再释放 T+2 资金")
                pending_rows = cur.execute(
                    """SELECT id, amount_cny FROM cash_settlements
                       WHERE account = ? AND status = 'pending'
                       ORDER BY settle_date ASC, id ASC""",
                    (account,),
                ).fetchall()
                sids = [int(r["id"]) for r in pending_rows]
                released_amt = round(sum(float(r["amount_cny"] or 0.0) for r in pending_rows), 4)
                if not sids or released_amt <= 1e-6:
                    if op_id_clean:
                        cur.execute(
                            """INSERT INTO sync_operations
                               (op_id, device_id, request_hash, status, result_json,
                                first_event_seq, last_event_seq, processed_at, ledger_epoch)
                               VALUES (?, ?, ?, 'APPLIED', ?, NULL, NULL, ?, ?)""",
                            (
                                op_id_clean,
                                source_device,
                                req_hash,
                                json.dumps({"released_cny": 0.0, "account_version": cur_ver}, sort_keys=True),
                                now,
                                cur_epoch,
                            ),
                        )
                        self.conn.commit()
                    else:
                        self.conn.rollback()
                    return 0.0
                for sid in sids:
                    cur.execute(
                        "UPDATE cash_settlements SET status = 'settled', settled_at = ? WHERE id = ?",
                        (now, sid),
                    )
                cur.execute(
                    "UPDATE accounts SET cash_cny = cash_cny + ?, updated_at = ? WHERE account = ?",
                    (released_amt, now, account),
                )
                acct_ver = self._bump_account_version(cur, account, now)
                cash_after = cur.execute("SELECT cash_cny FROM accounts WHERE account = ?", (account,)).fetchone()
                new_cash = float(cash_after["cash_cny"] if cash_after else 0.0)
                ev_seq = self._emit_event(
                    cur,
                    account=account,
                    event_type="CASH_SETTLED",
                    entity_id=account,
                    account_version=acct_ver,
                    payload={
                        "settlement_ids": sids,
                        "released_cny": released_amt,
                        "cash_cny": round(new_cash, 4),
                        "t2_pending_cash_cny": 0.0,
                        "settle_date": today,
                    },
                    op_id=op_id_clean,
                    source_device=source_device,
                    now=now,
                )
                if op_id_clean:
                    cur.execute(
                        """INSERT INTO sync_operations
                           (op_id, device_id, request_hash, status, result_json,
                            first_event_seq, last_event_seq, processed_at, ledger_epoch)
                           VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)""",
                        (
                            op_id_clean,
                            source_device,
                            req_hash,
                            json.dumps(
                                {
                                    "released_cny": released_amt,
                                    "cash_cny": round(new_cash, 4),
                                    "account_version": acct_ver,
                                    "server_seq": ev_seq,
                                },
                                sort_keys=True,
                            ),
                            ev_seq,
                            ev_seq,
                            now,
                            cur_epoch,
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            if account == REAL_ACCOUNT:
                self.sync_to_config_and_snapshot()
            return released_amt

    def sync_to_config_and_snapshot(self) -> None:
        """Sync real account cash, pending cash, holdings, and watchlist to config and snapshot."""
        if not self._external_sync_enabled:
            return
        # Paths
        project_root = Path(os.path.dirname(__file__)).parent
        config_path = project_root / "jobs" / "market_monitor_config.json"
        snapshot_path = project_root / "data" / "market_monitor" / "latest_window.json"

        if not config_path.exists():
            return

        try:
            self._publish_account_views(config_path, snapshot_path)
        except Exception:
            # SQLite has already committed. Reporting a failed trade here would
            # invite another manual fill; keep the last complete projections.
            log.exception("账户已入账，本地配置或快照刷新失败；请勿重复记账")

    def _publish_account_views(self, config_path: Path, snapshot_path: Path) -> None:
        with self._lock, json_writer_lock(config_path), json_writer_lock(snapshot_path):
            config = json.loads(config_path.read_text(encoding="utf-8"))

            total_assets = float(config.get("total_assets", 0.0) or 0.0)

            # Read a single committed SQLite version without triggering settlement.
            with self.conn:
                self.conn.execute("BEGIN")
                balance = self.conn.execute("SELECT cash_cny, initialized_from FROM accounts WHERE account = ?",
                                            (REAL_ACCOUNT,)).fetchone()
                if balance is None:
                    return
                config["cash"] = round(balance["cash_cny"], 2)
                config["t2_pending_cash"] = round(self._pending_cash(REAL_ACCOUNT), 2)
                ledger_holdings = self.list_holdings(REAL_ACCOUNT)
                is_desktop_mirror = str(balance["initialized_from"] or "") == "desktop_sync"

            # Create map of existing config details (holdings & watchlist) to preserve target_position_pct, sector_source, etc.
            existing_details = {}
            for s in list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or []):
                sym = str(s.get("symbol")).strip().upper()
                if sym:
                    existing_details[sym] = s

            # Construct new holdings and watchlist lists from ledger
            new_holdings = []
            new_watchlist = []

            for h in ledger_holdings:
                sym = str(h["symbol"]).strip().upper()
                # Start with existing config item details if present to preserve other keys
                item = dict(existing_details.get(sym, {}))

                item["symbol"] = h["symbol"]
                item["name"] = h["name"] or item.get("name", h["symbol"])
                item["market"] = h["market"] or item.get("market", "a")
                item["sector"] = h["sector"] or item.get("sector", "")
                item["industry"] = h["industry"] or item.get("industry", "")
                item["min_lot_size"] = int(h["min_lot_size"] or 100)

                units = float(h["units"] or 0.0)
                cost = float(h["avg_cost"] or 0.0)

                if units > 0:
                    item["units"] = units
                    item["cost"] = cost
                    item["position_pct"] = round((units * cost) / total_assets * 100.0, 4) if total_assets > 0 else 0.0
                    new_holdings.append(item)
                else:
                    # watchlist item
                    item.pop("units", None)
                    item["cost"] = 0.0
                    item["position_pct"] = 0.0
                    new_watchlist.append(item)

            # 守护：当账本持仓为空但配置文件已有 holdings/watchlist 时，
            # 说明账本尚未同步完成（例如 import_monitor_config 后台任务还在排队），
            # 保留配置中的持仓/自选数据，仅同步现金字段，防止竞态覆盖。
            if not new_holdings and not new_watchlist:
                if not is_desktop_mirror and (config.get("holdings") or config.get("watchlist")):
                    # 账本空、配置非空 → 保留配置数据
                    pass
                else:
                    config["holdings"] = []
                    config["watchlist"] = []
            else:
                config["holdings"] = new_holdings
                config["watchlist"] = new_watchlist

            # Write config to disk
            atomic_write_json(config_path, config)

            # Update snapshot without destroying the current monitor results.
            # Rebuilding from config here drops all other actionable cards after
            # the user records one trade, so preserve existing rows and only
            # refresh account-backed fields.
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8")) if snapshot_path.exists() else None
            if snapshot is None or (ledger_holdings and not snapshot.get("rows")):
                try:
                    from scripts.monitor_window_services import _snapshot_from_config

                    snapshot = _snapshot_from_config(config, {}, config_path, "实时同步账本数据")
                except ImportError:
                    snapshot = {
                        "version": 1,
                        "generated_at": datetime.now().isoformat(timespec="seconds"),
                        "round_time": "sync",
                        "message": "实时同步账本数据",
                        "counts": {"symbols": len(ledger_holdings), "action_required": 0, "errors": 0},
                        "rows": [
                            {
                                "symbol": h["symbol"],
                                "name": h.get("name") or h["symbol"],
                                "market": h.get("market") or "a",
                                "sector": h.get("sector") or "",
                                "industry": h.get("industry") or "",
                                "min_lot_size": int(h.get("min_lot_size") or 100),
                                "units": round(float(h.get("units") or 0.0), 4),
                                "is_holding": float(h.get("units") or 0.0) > 0,
                                "cost": float(h.get("avg_cost") or 0.0) if float(h.get("units") or 0.0) > 0 else 0.0,
                                "position_pct": (
                                    round((float(h.get("units") or 0.0) * float(h.get("avg_cost") or 0.0)) / total_assets * 100.0, 4)
                                    if total_assets > 0 else 0.0
                                ),
                                "price": {
                                    "current": float(h.get("avg_cost") or 0.0),
                                    "prev_close": float(h.get("avg_cost") or 0.0),
                                    "change_pct": 0.0,
                                },
                                "state": "monitoring",
                                "success": True,
                            }
                            for h in ledger_holdings
                        ],
                    }
            else:
                holding_by_symbol = {
                    str(h["symbol"]).strip().upper(): h
                    for h in ledger_holdings
                }
                filtered_rows = []
                for row in snapshot.get("rows") or []:
                    sym = str(row.get("symbol") or "").strip().upper()
                    holding = holding_by_symbol.get(sym)
                    if not holding:
                        if holding_by_symbol or is_desktop_mirror:
                            continue
                        filtered_rows.append(row)
                        continue
                    units = float(holding.get("units") or 0.0)
                    avg_cost = float(holding.get("avg_cost") or 0.0)
                    row["units"] = round(units, 4)
                    row["cost"] = avg_cost if units > 0 else 0.0
                    row["position_pct"] = round((units * avg_cost) / total_assets * 100.0, 4) if total_assets > 0 else 0.0
                    row["is_holding"] = units > 0
                    row["market"] = holding.get("market") or row.get("market", "a")
                    row["sector"] = holding.get("sector") or row.get("sector", "")
                    row["industry"] = holding.get("industry") or row.get("industry", "")
                    row["min_lot_size"] = int(holding.get("min_lot_size") or row.get("min_lot_size") or 100)
                    filtered_rows.append(row)
                snapshot["rows"] = filtered_rows
                counts = dict(snapshot.get("counts") or {})
                counts.update({
                    "symbols": len(filtered_rows),
                    "action_required": sum(1 for row in filtered_rows if row.get("state") == "action_required"),
                    "errors": sum(1 for row in filtered_rows if not row.get("success", True)),
                })
                snapshot["counts"] = counts
                snapshot["generated_at"] = datetime.now().isoformat(timespec="seconds")
                snapshot["message"] = "实时同步账本数据"
            snapshot["cash_cny"] = config["cash"]
            snapshot["available_cash_cny"] = config["cash"]
            snapshot["t2_pending_cash_cny"] = config["t2_pending_cash"]
            snapshot["total_cash_cny"] = round(config["cash"] + config["t2_pending_cash"], 2)
            snapshot["total_assets_cny"] = round(total_assets, 2)
            try:
                from jobs.trading_mode import DEFAULT_TRADING_MODE, trading_mode_payload

                snapshot["trading_mode"] = trading_mode_payload(config.get("trading_mode", DEFAULT_TRADING_MODE))
            except Exception:
                pass
            atomic_write_json(snapshot_path, snapshot)

    # ==========================================
    # Phase 1A: Consistent Read Snapshots & Device Pairing
    # ==========================================

    @staticmethod
    def _hash_secret(secret: str) -> str:
        return hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()

    def create_pairing_code(self, *, ttl_seconds: int = 300, role: str = "mobile_sync") -> Dict[str, Any]:
        """Create a single-use short-lived pairing code for binding an Android client."""
        raw_code = f"{secrets.randbelow(900000) + 100000}"
        code_hash = self._hash_secret(raw_code)
        now_dt = datetime.now(timezone.utc)
        expires_dt = now_dt + timedelta(seconds=max(60, int(ttl_seconds)))
        now_str = now_dt.isoformat(timespec="seconds")
        exp_str = expires_dt.isoformat(timespec="seconds")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur.execute("DELETE FROM sync_pairing_codes WHERE expires_at <= ? OR used_at IS NOT NULL", (now_str,))
                cur.execute(
                    """INSERT INTO sync_pairing_codes (code_hash, role, created_at, expires_at)
                       VALUES (?, ?, ?, ?)""",
                    (code_hash, role, now_str, exp_str),
                )
                server_id, ledger_epoch = self._ensure_sync_metadata(cur)
                self.conn.commit()
                return {
                    "pairing_code": raw_code,
                    "expires_at": exp_str,
                    "role": role,
                    "server_id": server_id,
                    "ledger_epoch": ledger_epoch,
                }
            except Exception:
                self.conn.rollback()
                raise

    def pair_device(
        self,
        pairing_code: str,
        *,
        device_name: str,
        device_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Redeem a single-use pairing code for a per-device 32-byte bearer token."""
        code_clean = str(pairing_code or "").strip()
        if not code_clean:
            raise ValueError("pairing_code is required")
        code_hash = self._hash_secret(code_clean)
        dev_id = str(device_id or "").strip() or f"dev_{uuid.uuid4().hex[:16]}"
        dev_name = str(device_name or "android-device").strip()[:80]
        raw_token = secrets.token_urlsafe(32)
        token_hash = self._hash_secret(raw_token)
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat(timespec="seconds")
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                row = cur.execute(
                    "SELECT * FROM sync_pairing_codes WHERE code_hash = ?",
                    (code_hash,),
                ).fetchone()
                if row is None or row["used_at"] is not None:
                    raise PermissionError("Invalid or already used pairing code")
                exp_raw = str(row["expires_at"] or "")
                try:
                    exp_dt = datetime.fromisoformat(exp_raw)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    else:
                        exp_dt = exp_dt.astimezone(timezone.utc)
                except ValueError:
                    exp_dt = datetime.min.replace(tzinfo=timezone.utc)
                if exp_dt <= now_dt:
                    raise PermissionError("Pairing code has expired")
                claimed = cur.execute(
                    """UPDATE sync_pairing_codes
                       SET used_at = ?, used_by_device = ?
                       WHERE code_hash = ? AND used_at IS NULL""",
                    (now_str, dev_id, code_hash),
                )
                if claimed.rowcount != 1:
                    raise PermissionError("Pairing code already consumed")
                role = str(row["role"] or "mobile_readonly")
                cur.execute(
                    """INSERT INTO sync_devices
                       (device_id, device_name, token_hash, role, status, created_at, last_seen_at, revoked_at)
                       VALUES (?, ?, ?, ?, 'active', ?, ?, NULL)
                       ON CONFLICT(device_id) DO UPDATE SET
                         device_name = excluded.device_name,
                         token_hash = excluded.token_hash,
                         role = excluded.role,
                         status = 'active',
                         last_seen_at = excluded.last_seen_at,
                         revoked_at = NULL""",
                    (dev_id, dev_name, token_hash, role, now_str, now_str),
                )
                server_id, ledger_epoch = self._ensure_sync_metadata(cur)
                self.conn.commit()
                return {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "device_token": raw_token,
                    "role": role,
                    "server_id": server_id,
                    "ledger_epoch": ledger_epoch,
                    "paired_at": now_str,
                }
            except Exception:
                self.conn.rollback()
                raise

    def authenticate_device(self, raw_token: str) -> Optional[Dict[str, Any]]:
        """Validate a device bearer token. Returns status metadata or None."""
        tok = str(raw_token or "").strip()
        if not tok:
            return None
        token_hash = self._hash_secret(tok)
        now_str = _now()
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sync_devices WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            info = dict(row)
            if info.get("status") == "active":
                with self.conn:
                    self.conn.execute(
                        "UPDATE sync_devices SET last_seen_at = ? WHERE device_id = ?",
                        (now_str, info["device_id"]),
                    )
            return info

    def list_devices(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """SELECT device_id, device_name, role, status, created_at, last_seen_at, revoked_at
                   FROM sync_devices ORDER BY created_at DESC"""
            ).fetchall()
        return [dict(r) for r in rows]

    def get_device_state(self, device_id: str) -> Optional[Dict[str, Any]]:
        """Lightweight read of active status & role for connected WebSocket streams."""
        dev_id = str(device_id or "").strip()
        if not dev_id:
            return None
        with self._lock:
            row = self.conn.execute(
                """SELECT device_id, role, status
                   FROM sync_devices WHERE device_id = ?""",
                (dev_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def revoke_device(self, device_id: str) -> bool:
        now_str = _now()
        with self._lock:
            with self.conn:
                cur = self.conn.execute(
                    """UPDATE sync_devices
                       SET status = 'revoked', revoked_at = ?
                       WHERE device_id = ? AND status = 'active'""",
                    (now_str, device_id),
                )
            return cur.rowcount == 1

    def set_device_role(self, device_id: str, role: str) -> bool:
        """Promote or demote a paired device between mobile_readonly and mobile_sync."""
        if role not in {"mobile_readonly", "mobile_sync", "mobile_rw"}:
            raise ValueError(f"unsupported device role: {role}")
        with self._lock:
            with self.conn:
                cur = self.conn.execute(
                    "UPDATE sync_devices SET role = ? WHERE device_id = ? AND status = 'active'",
                    (role, device_id),
                )
            return cur.rowcount == 1

    def apply_sync_push_batch(
        self,
        *,
        device_id: str,
        ledger_epoch: Optional[str],
        operations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Execute a batch of mobile outbox operations against the authoritative desktop ledger."""
        import math

        with self._lock:
            with self.conn:
                cur = self.conn.cursor()
                server_id, desktop_epoch = self._ensure_sync_metadata(cur)
        req_epoch = str(ledger_epoch or "").strip()
        if not req_epoch or req_epoch != str(desktop_epoch):
            raise ValueError(f"ledger_epoch_mismatch:{desktop_epoch}")

        results: List[Dict[str, Any]] = []
        for raw_op in operations:
            op_id = ""
            try:
                if not isinstance(raw_op, dict):
                    raise ValueError("operation must be a dict")
                op_id = str(raw_op.get("op_id") or "").strip()
                op_type = str(raw_op.get("op_type") or raw_op.get("type") or "").strip().upper()
                if "account" in raw_op:
                    if not isinstance(raw_op["account"], str):
                        raise ValueError("account must be a string")
                    account = raw_op["account"].strip().lower()
                else:
                    account = REAL_ACCOUNT
                base_ver_raw = raw_op.get("base_account_version")
                if base_ver_raw is not None:
                    if type(base_ver_raw) is not int:
                        raise ValueError("base_account_version must be an integer")
                    base_ver = base_ver_raw
                else:
                    base_ver = None
                payload = raw_op.get("payload")
                if payload is None:
                    payload = {}
                if not op_id or not op_type or not isinstance(payload, dict) or account != REAL_ACCOUNT:
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "INVALID_PAYLOAD",
                            "error_code": "INVALID_PAYLOAD",
                            "message": "无效的同步操作格式或不允许写入非 real 账户",
                        }
                    )
                    continue

                # Validate ADD_WATCHLIST min_lot_size BEFORE idempotency check (reject 0, False, floats)
                if op_type == "ADD_WATCHLIST" and "min_lot_size" in payload and payload["min_lot_size"] is not None:
                    lot_chk = payload["min_lot_size"]
                    if type(lot_chk) is not int or lot_chk < 1:
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "INVALID_PAYLOAD",
                                "error_code": "INVALID_PAYLOAD",
                                "message": "min_lot_size 必须为正整数",
                            }
                        )
                        continue

                # Mandatory positive base_account_version guard BEFORE idempotency check
                if op_type in {"CORRECT_CASH", "RELEASE_T2_CASH", "DELETE_WATCHLIST"} and (base_ver is None or base_ver <= 0):
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "INVALID_PAYLOAD",
                            "error_code": "INVALID_PAYLOAD",
                            "message": f"{op_type} 必须携带有效的正整数 base_account_version",
                        }
                    )
                    continue

                # Strict epoch-scoped idempotency check (reject blank/whitespace-only legacy epochs)
                with self._lock:
                    existing_any = self.conn.execute(
                        "SELECT * FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                existing_op = None
                if existing_any is not None:
                    row_ep = str(existing_any["ledger_epoch"] or "").strip()
                    if not row_ep:
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "CONFLICT",
                                "error_code": "EPOCH_MISMATCH",
                                "message": "检测到旧版本迁移且缺少账本世代来源的历史操作记录，请人工核对后再决定是否重试",
                            }
                        )
                        continue
                    if row_ep == req_epoch:
                        existing_op = existing_any
                if existing_op is not None:
                    saved_res = json.loads(existing_op["result_json"] or "{}")
                    try:
                        hash_payload = dict(payload)
                        if op_type == "RECORD_MANUAL_FILL":
                            sym_u = str(payload.get("symbol") or "").strip().upper()
                            dec_u = str(payload.get("decision_id") or "").strip()
                            idem_u = str(payload.get("idempotency_key") or "").strip()
                            if not idem_u and dec_u:
                                idem_u = f"real:{dec_u}"
                            elif not idem_u:
                                idem_u = f"real:op:{op_id}"
                            hash_payload = {
                                **payload,
                                "symbol": sym_u,
                                "market": str(payload.get("market") or "").strip().lower(),
                                "note": str(payload.get("note") or ""),
                                "idempotency_key": idem_u,
                            }
                        exp_hash = self._canonical_op_hash(op_type, REAL_ACCOUNT, hash_payload)
                    except Exception:
                        exp_hash = ""
                    if exp_hash != str(existing_op["request_hash"]):
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "CONFLICT",
                                "error_code": "IDEMPOTENCY_MISMATCH",
                                "message": "同一 op_id 携带了不同操作内容，请核对账本",
                            }
                        )
                        continue
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "ALREADY_APPLIED",
                            "server_seq": existing_op["last_event_seq"],
                            "account_version": saved_res.get("account_version"),
                            "server_trade_id": saved_res.get("server_trade_id") or saved_res.get("id"),
                            "message": "该操作已幂等确认",
                        }
                    )
                    continue

                if op_type == "RECORD_MANUAL_FILL":
                    sym = str(payload.get("symbol") or "").strip().upper()
                    direction = str(payload.get("direction") or "").strip().upper()
                    units_val = float(payload.get("units"))
                    price_val = float(payload.get("price"))
                    if (
                        not sym
                        or direction not in {"BUY", "SELL"}
                        or not math.isfinite(units_val)
                        or not math.isfinite(price_val)
                        or units_val <= 0
                        or price_val <= 0
                    ):
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "INVALID_PAYLOAD",
                                "error_code": "INVALID_PAYLOAD",
                                "message": "无效的标的、买卖方向、数量或价格",
                            }
                        )
                        continue
                    t_date_raw = str(payload.get("trade_date") or "").strip()[:10] or None
                    max_tid_row = self.conn.execute(
                        "SELECT COALESCE(MAX(id), 0) AS m FROM trades WHERE account = ?",
                        (REAL_ACCOUNT,),
                    ).fetchone()
                    max_tid_before = int(max_tid_row["m"]) if max_tid_row else 0
                    trade = self.apply_user_trade(
                        symbol=sym,
                        direction=direction,
                        units=units_val,
                        price=price_val,
                        trade_date=t_date_raw,
                        note=str(payload.get("note") or ""),
                        decision_id=str(payload.get("decision_id") or "").strip() or None,
                        idempotency_key=str(payload.get("idempotency_key") or "").strip() or None,
                        op_id=op_id,
                        executed_at=str(payload.get("executed_at") or "").strip() or None,
                        source_device=device_id,
                        market=str(payload.get("market") or "").strip() or None,
                        expected_epoch=req_epoch,
                    )
                    srv_tid = int(trade.server_trade_id or trade.id or 0)
                    was_dedup = srv_tid > 0 and srv_tid <= max_tid_before
                    op_row = self.conn.execute(
                        "SELECT last_event_seq FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "ALREADY_APPLIED" if was_dedup else "APPLIED",
                            "server_seq": int(op_row["last_event_seq"]) if op_row and op_row["last_event_seq"] else None,
                            "account_version": trade.account_version,
                            "server_trade_id": trade.server_trade_id or trade.id,
                            "message": f"{sym} {direction} 已入桌面权威账本",
                        }
                    )
                elif op_type == "ADD_WATCHLIST":
                    sym = str(payload.get("symbol") or "").strip().upper()
                    if not sym:
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "INVALID_PAYLOAD",
                                "error_code": "INVALID_PAYLOAD",
                                "message": "自选股代码不能为空",
                            }
                        )
                        continue
                    min_lot_raw = payload.get("min_lot_size")
                    if min_lot_raw is not None:
                        if type(min_lot_raw) is not int or min_lot_raw < 1:
                            results.append(
                                {
                                    "op_id": op_id,
                                    "status": "INVALID_PAYLOAD",
                                    "error_code": "INVALID_PAYLOAD",
                                    "message": "min_lot_size 必须为正整数",
                                }
                            )
                            continue
                        min_lot_val = min_lot_raw
                    else:
                        min_lot_val = 200 if sym.startswith("688") else 100
                    self.add_holding(
                        REAL_ACCOUNT,
                        sym,
                        str(payload.get("name") or sym),
                        str(payload.get("market") or "a"),
                        str(payload.get("sector") or ""),
                        str(payload.get("industry") or payload.get("sector") or ""),
                        0.0,
                        0.0,
                        min_lot_size=min_lot_val,
                        op_id=op_id,
                        source_device=device_id,
                        expected_epoch=req_epoch,
                    )
                    op_row = self.conn.execute(
                        "SELECT last_event_seq, result_json FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    saved_r = json.loads(op_row["result_json"]) if op_row else {}
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "APPLIED",
                            "server_seq": op_row["last_event_seq"] if op_row else None,
                            "account_version": saved_r.get("account_version"),
                            "message": f"已加入桌面自选: {sym}",
                        }
                    )
                elif op_type == "DELETE_WATCHLIST":
                    sym = str(payload.get("symbol") or "").strip().upper()
                    if not sym:
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "INVALID_PAYLOAD",
                                "error_code": "INVALID_PAYLOAD",
                                "message": "自选股代码不能为空",
                            }
                        )
                        continue
                    self.delete_holding(
                        REAL_ACCOUNT,
                        sym,
                        expected_account_version=base_ver,
                        op_id=op_id,
                        source_device=device_id,
                        expected_epoch=req_epoch,
                    )
                    op_row = self.conn.execute(
                        "SELECT last_event_seq, result_json FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    saved_r = json.loads(op_row["result_json"]) if op_row else {}
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "APPLIED",
                            "server_seq": op_row["last_event_seq"] if op_row else None,
                            "account_version": saved_r.get("account_version"),
                            "message": f"已从桌面删除关注: {sym}",
                        }
                    )
                elif op_type == "CORRECT_CASH":
                    cash_raw = payload.get("cash_cny") if "cash_cny" in payload else payload.get("cash")
                    t2_raw = payload.get("t2_pending_cash_cny") if "t2_pending_cash_cny" in payload else payload.get("t2_pending")
                    if cash_raw is None:
                        raise TypeError("missing cash_cny")
                    cash_val = float(cash_raw)
                    t2_val = float(t2_raw) if t2_raw is not None else None
                    if not math.isfinite(cash_val) or cash_val < 0 or (t2_val is not None and (not math.isfinite(t2_val) or t2_val < 0)):
                        results.append(
                            {
                                "op_id": op_id,
                                "status": "INVALID_PAYLOAD",
                                "error_code": "INVALID_PAYLOAD",
                                "message": "资金金额必须为非负有限数字",
                            }
                        )
                        continue
                    self.correct_cash(
                        REAL_ACCOUNT,
                        cash_val,
                        t2_pending=t2_val,
                        expected_version=base_ver,
                        op_id=op_id,
                        source_device=device_id,
                        expected_epoch=req_epoch,
                    )
                    op_row = self.conn.execute(
                        "SELECT last_event_seq, result_json FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    saved_r = json.loads(op_row["result_json"]) if op_row else {}
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "APPLIED",
                            "server_seq": op_row["last_event_seq"] if op_row else None,
                            "account_version": saved_r.get("account_version"),
                            "message": "桌面资金修正成功",
                        }
                    )
                elif op_type == "RELEASE_T2_CASH":
                    released = self.release_pending_t2_cash(
                        REAL_ACCOUNT,
                        expected_version=base_ver,
                        op_id=op_id,
                        source_device=device_id,
                        expected_epoch=req_epoch,
                    )
                    op_row = self.conn.execute(
                        "SELECT last_event_seq, result_json FROM sync_operations WHERE op_id = ?",
                        (op_id,),
                    ).fetchone()
                    saved_r = json.loads(op_row["result_json"]) if op_row else {}
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "APPLIED",
                            "server_seq": op_row["last_event_seq"] if op_row else None,
                            "account_version": saved_r.get("account_version"),
                            "message": f"已释放桌面 T+2 待交收资金 ¥{released:.2f}",
                        }
                    )
                else:
                    results.append(
                        {
                            "op_id": op_id,
                            "status": "INVALID_PAYLOAD",
                            "error_code": "UNSUPPORTED_OP",
                            "message": f"不支持的同步操作类型: {op_type}",
                        }
                    )
            except TradeConflict as exc:
                msg = str(exc)
                err_code = "VERSION_CONFLICT" if "版本已变更" in msg else "IDEMPOTENCY_MISMATCH"
                results.append(
                    {
                        "op_id": op_id,
                        "status": "CONFLICT",
                        "error_code": err_code,
                        "message": msg,
                    }
                )
            except ValueError as exc:
                msg = str(exc)
                if msg.startswith("ledger_epoch_mismatch"):
                    raise
                low = msg.lower()
                if "insufficient cash" in low:
                    err_code = "INSUFFICIENT_CASH"
                elif "t+1" in low or "sellable" in low or "可卖" in msg:
                    err_code = "T1_VIOLATION"
                elif "不能删除持仓" in msg:
                    err_code = "HOLDING_NONZERO"
                elif "has no holding" in low or "insufficient" in low:
                    err_code = "INSUFFICIENT_HOLDINGS"
                elif "禁止乱序跨日补录" in msg:
                    err_code = "BACKDATE_CONFLICT"
                else:
                    err_code = "INVALID_PAYLOAD"
                status = "INVALID_PAYLOAD" if err_code == "INVALID_PAYLOAD" else "CONFLICT"
                results.append(
                    {
                        "op_id": op_id,
                        "status": status,
                        "error_code": err_code,
                        "message": msg,
                    }
                )
            except (TypeError, KeyError, OverflowError) as exc:
                results.append(
                    {
                        "op_id": op_id,
                        "status": "INVALID_PAYLOAD",
                        "error_code": "INVALID_PAYLOAD",
                        "message": f"同步参数格式错误: {exc}",
                    }
                )

        seq_row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS latest_seq FROM sync_events WHERE ledger_epoch = ?",
            (desktop_epoch,),
        ).fetchone()
        return {
            "ok": True,
            "server_id": server_id,
            "ledger_epoch": desktop_epoch,
            "latest_seq": int(seq_row["latest_seq"] if seq_row else 0),
            "results": results,
        }

    def get_sync_handshake(self) -> Dict[str, Any]:
        """Single consistent read-only snapshot of server identity, epoch, seqs, and versions."""
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            cur = self.conn.cursor()
            server_id, ledger_epoch = self._ensure_sync_metadata(cur)
            seq_row = cur.execute(
                """SELECT COALESCE(MAX(seq), 0) AS latest_seq,
                          COALESCE(MIN(seq), 0) AS min_seq
                   FROM sync_events WHERE ledger_epoch = ?""",
                (ledger_epoch,),
            ).fetchone()
            acct_rows = cur.execute(
                "SELECT account, COALESCE(version, 1) AS version FROM accounts"
            ).fetchall()
            versions = {str(r["account"]): int(r["version"]) for r in acct_rows}
        return {
            "protocol_version": 1,
            "server_id": server_id,
            "ledger_epoch": ledger_epoch,
            "schema_version": SCHEMA_VERSION,
            "latest_seq": int(seq_row["latest_seq"] if seq_row else 0),
            "min_available_seq": int(seq_row["min_seq"] if seq_row else 0),
            "account_versions": versions,
            "server_time": _now(),
        }

    def get_sync_snapshot(self, *, account: str = REAL_ACCOUNT, trades_limit: int = 200) -> Dict[str, Any]:
        """Read complete authoritative account baseline inside one SQLite read transaction (no writes)."""
        _validate_account(account)
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            cur = self.conn.cursor()
            server_id, ledger_epoch = self._ensure_sync_metadata(cur)
            seq_row = cur.execute(
                "SELECT COALESCE(MAX(seq), 0) AS latest_seq FROM sync_events WHERE ledger_epoch = ?",
                (ledger_epoch,),
            ).fetchone()
            snapshot_seq = int(seq_row["latest_seq"] if seq_row else 0)
            acct_row = cur.execute(
                "SELECT * FROM accounts WHERE account = ?",
                (account,),
            ).fetchone()
            acct_dict = dict(acct_row) if acct_row else {}
            pending_rows = cur.execute(
                """SELECT * FROM cash_settlements
                   WHERE account = ? AND status = 'pending'
                   ORDER BY settle_date ASC, id ASC""",
                (account,),
            ).fetchall()
            pending_list = [dict(r) for r in pending_rows]
            pending_total = round(sum(float(r.get("amount_cny") or 0.0) for r in pending_list), 4)
            holdings_rows = cur.execute(
                "SELECT * FROM holdings WHERE account = ? ORDER BY symbol ASC",
                (account,),
            ).fetchall()
            deleted_rows = cur.execute(
                "SELECT symbol, deleted_at FROM deleted_holdings WHERE account = ? ORDER BY symbol ASC",
                (account,),
            ).fetchall()
            trades_rows = cur.execute(
                """SELECT * FROM trades WHERE account = ?
                   ORDER BY id DESC LIMIT ?""",
                (account, max(1, int(trades_limit))),
            ).fetchall()
        trades_list = []
        for r in reversed(trades_rows):
            d = dict(r)
            if d.get("server_trade_id") is None:
                d["server_trade_id"] = int(d["id"])
            trades_list.append(d)
        return {
            "protocol_version": 1,
            "server_id": server_id,
            "ledger_epoch": ledger_epoch,
            "snapshot_seq": snapshot_seq,
            "account": account,
            "account_version": int(acct_dict.get("version") or 1),
            "cash_cny": round(float(acct_dict.get("cash_cny") or 0.0), 4),
            "t2_pending_cash_cny": pending_total,
            "initial_equity_cny": round(float(acct_dict.get("initial_equity_cny") or 0.0), 4),
            "updated_at": acct_dict.get("updated_at") or _now(),
            "holdings": [dict(r) for r in holdings_rows],
            "deleted_holdings": [dict(r) for r in deleted_rows],
            "cash_settlements": pending_list,
            "trades": trades_list,
        }

    def get_sync_events(
        self,
        *,
        since_seq: int = 0,
        limit: int = 500,
        expected_epoch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read incremental sync events strictly after since_seq in a single transaction."""
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            cur = self.conn.cursor()
            server_id, ledger_epoch = self._ensure_sync_metadata(cur)
            if expected_epoch and expected_epoch != ledger_epoch:
                raise ValueError(f"ledger_epoch_mismatch:{ledger_epoch}")
            bounds = cur.execute(
                """SELECT COALESCE(MIN(seq), 0) AS min_seq,
                          COALESCE(MAX(seq), 0) AS max_seq
                   FROM sync_events WHERE ledger_epoch = ?""",
                (ledger_epoch,),
            ).fetchone()
            min_seq = int(bounds["min_seq"] if bounds else 0)
            high_watermark = int(bounds["max_seq"] if bounds else 0)
            if since_seq > 0 and min_seq > 0 and since_seq < min_seq - 1:
                raise ValueError("cursor_expired")
            fetch_limit = max(1, min(1000, int(limit)))
            rows = cur.execute(
                """SELECT * FROM sync_events
                   WHERE ledger_epoch = ? AND seq > ?
                   ORDER BY seq ASC LIMIT ?""",
                (ledger_epoch, int(since_seq), fetch_limit + 1),
            ).fetchall()
        has_more = len(rows) > fetch_limit
        sliced = rows[:fetch_limit]
        events = []
        for r in sliced:
            item = dict(r)
            try:
                item["payload"] = json.loads(item.pop("payload_json") or "{}")
            except Exception:
                item["payload"] = {}
                item.pop("payload_json", None)
            events.append(item)
        next_seq = int(events[-1]["seq"]) if events else int(since_seq)
        return {
            "server_id": server_id,
            "ledger_epoch": ledger_epoch,
            "from_seq": int(since_seq),
            "next_seq": next_seq,
            "high_watermark": high_watermark,
            "has_more": has_more,
            "events": events,
        }


def _validate_account(account: str) -> None:
    if account not in VALID_ACCOUNTS:
        raise ValueError(f"account must be one of {sorted(VALID_ACCOUNTS)}, got {account!r}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_column(cur: sqlite3.Cursor, table: str, column: str, definition: str) -> None:
    existing = {row[1] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _is_hk_market(symbol: str, market: str) -> bool:
    market_text = str(market or "").strip().lower()
    symbol_text = str(symbol or "").strip().upper()
    return market_text in {"hk", "hkg", "hongkong"} or symbol_text.endswith(".HK") or (
        symbol_text.isdigit() and len(symbol_text) == 5
    )


def _is_a_share_market(symbol: str, market: str) -> bool:
    market_text = str(market or "").strip().lower()
    symbol_text = str(symbol or "").strip().upper()
    if market_text in {"a", "ashare", "a-share", "cn", "china", "sse", "szse", "sh", "sz"}:
        return True
    return symbol_text.isdigit() and len(symbol_text) == 6


def _settlement_date(trade_date: str, *, sessions: int, calendar_code: str) -> str:
    base = datetime.strptime(trade_date[:10], "%Y-%m-%d").date()
    try:
        import exchange_calendars as xcal  # type: ignore

        cal = xcal.get_calendar(calendar_code)
        current = base.isoformat()
        if not cal.is_session(current):
            current = cal.date_to_session(current, direction="next").date().isoformat()
        session = current
        for _ in range(max(0, sessions)):
            session = cal.next_session(session).date().isoformat()
        return session
    except Exception:
        current = base
        remaining = max(0, sessions)
        while remaining > 0:
            current += timedelta(days=1)
            if current.weekday() < 5:
                remaining -= 1
        return current.isoformat()


def _append_note(note: str, extra: str) -> str:
    note = str(note or "").strip()
    extra = str(extra or "").strip()
    if not note:
        return extra
    if not extra:
        return note
    return f"{note};{extra}"


def _min_lot_size(stock: Dict[str, Any]) -> int:
    if int(stock.get("min_lot_size") or 0) > 0:
        return int(stock["min_lot_size"])
    return 100


def _seed_units(stock: Dict[str, Any], total_assets: float) -> float:
    """从 config 的单条持仓推算播种股数（单一可信源）。

    两种来源，优先级 explicit units > position_pct：
    - 若 config 显式给了 ``units``，直接用（用户精确录入）。
    - 否则按 ``position_pct`` 反推：units = total_assets * pct% / avg_cost。

    返回 0 表示该条不构成实际持仓（缺 cost / pct=0 / 无 total_assets，
    典型是 watchlist 观察标的）。

    抽成 helper 是因为这个公式原本在 initialize_from_monitor_config 和
    sync_real_from_monitor_config 各写了一份，是跨入口漂移的典型隐患
    （见 CLAUDE.md 分层契约）。基线 initial_equity 也依赖它，必须单点可信。
    """
    if "units" in stock:
        return float(stock.get("units", 0) or 0)
    position_pct = float(stock.get("position_pct", 0) or 0)
    avg_cost = float(stock.get("cost", 0) or 0)
    if position_pct > 0 and avg_cost > 0 and total_assets > 0:
        return (total_assets * position_pct / 100.0) / avg_cost
    return 0.0


def _seed_equity(config: Dict[str, Any]) -> float:
    """播种时刻的真实账户权益 = 现金 + Σ(播种股数 × 成本价)。

    这是 day-0 的 total_value，必须作为 initial_equity_cny 的基线，
    否则零交易首日就会算出虚假盈亏（详见下方调用点注释）。
    """
    cash = float(config.get("cash", 0) or 0)
    total_assets = float(config.get("total_assets", 0) or 0)
    stocks = list(config.get("holdings", []) or []) + list(config.get("watchlist", []) or [])
    holdings_cost = 0.0
    for stock in stocks:
        units = _seed_units(stock, total_assets)
        avg_cost = float(stock.get("cost", 0) or 0)
        holdings_cost += units * avg_cost
    return cash + holdings_cost


def _sync_real_from_config_enabled(config: Dict[str, Any]) -> bool:
    env = os.getenv("INVEST_SYNC_REAL_FROM_CONFIG")
    if env is not None:
        return env.strip().lower() not in {"0", "false", "no", "off"}
    return bool(config.get("sync_real_account_from_config", True))


def _round_down_to_lot(units: float, lot: int) -> float:
    if lot <= 1:
        return max(0.0, units)
    return float(int(units // lot) * lot)


def prices_from_sina_result(prices: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
    return {
        symbol: float(info.get("price") or 0)
        for symbol, info in prices.items()
        if float(info.get("price") or 0) > 0
    }


def trigger_background_backfill(symbols: List[str]) -> None:
    import threading
    t = threading.Thread(target=_bg_backfill_task, args=(symbols,), daemon=True)
    t.start()


def _bg_backfill_task(symbols: List[str]) -> None:
    try:
        from utils.akshare_data import get_history_data
        from scripts.monitor_window_services import _compute_tech_from_local_history
    except ImportError:
        return

    updated_any = False
    for sym in symbols:
        sym = sym.strip().upper()
        if not sym:
            continue
        try:
            df = get_history_data(sym, period="2y")
            if df is not None and not df.empty:
                updated_any = True
        except Exception:
            pass

    if updated_any:
        try:
            project_root = Path(__file__).resolve().parent.parent
            snapshot_path = project_root / "data" / "market_monitor" / "latest_window.json"
            if not snapshot_path.exists():
                return
            technicals = {sym: _compute_tech_from_local_history(sym) for sym in symbols}
            with json_writer_lock(snapshot_path):
                data = json.loads(snapshot_path.read_text(encoding="utf-8"))
                changed = False
                for row in data.get("rows") or []:
                    tech = technicals.get(str(row.get("symbol") or "").strip().upper())
                    if tech and (tech.get("ma20") is not None or tech.get("ma120") is not None):
                        values = dict(row.get("technical") or {})
                        values.update({key: tech.get(key) for key in ("ma20", "ma120", "atr_pct")})
                        row["technical"] = values
                        changed = True
                if changed:
                    atomic_write_json(snapshot_path, data)
        except Exception:
            log.exception("历史指标回填未能刷新快照，保留旧文件")
