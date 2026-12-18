---
type: Reference
title: openInvest Android App Client
description: Overview of the openInvest Android Client architecture, standalone local Python engine, Route B vs P7 comparison UI, and scheduling service.
resource: ../../app
tags: [android, mobile, kotlin, compose, ui, chaquopy]
timestamp: 2026-12-18T15:30:00+08:00
---

# openInvest Android Client

The openInvest Android client is a standalone native Kotlin Jetpack Compose application embedding the full local Python quantitative engine via Chaquopy (no remote server dependency). It supports A-share Route B (`ashare_e30_cv_iv_v1`) portfolio optimization, isolated Shadow P7 (`ashare_transaction_cost_regularized_v1`) tracking, local market price/selection scheduling, and quick manual ledger accounting.

## Modular Component Structure
- **`MainActivity.kt`**: Initializes `phone_engine` via `LocalEngineBridge` in the app's private `files/` directory and starts the foreground service.
- **`MainScreen.kt`**: Main portfolio dashboard showing total assets, cash / T+2 pending cash, `RouteBVsP7Dialog` entry card, search bar, factor target overview bar, swipe-to-trade/delete holdings & watchlist cards, and bottom daily stock selection recommendations.
- **`StockCard.kt`**: Displays holding/watchlist cards (`onClick` card-tap detail dialog intentionally disabled) and `BehavioralFactorTargetBar` (`"路线B · E30目标前四"` when running E30, `"行为因子目标前四"` otherwise).
- **`RouteBVsP7Dialog.kt`**: Dedicated comparison view comparing live Route B vs isolated Shadow P7 with an interactive Canvas **daily return curve chart**, drawdown/spread KPIs, CV volatility cap badge, target pool comparison (strict Top-4 vs Top-7 retention), per-holding **position diffs & Chinese change explanations**, and recent operation diffs.
- **`AutoRefreshService.kt`**: Foreground service (`START_STICKY`) that refreshes prices locally every 3 minutes, runs full local Route B + Shadow P7 analysis every 5th cycle (~15 min) during A-share trading hours, and runs local stock selection daily at 12:00 and 15:00 (`Asia/Shanghai`).
- **`LocalEngineBridge.kt` / `phone_engine.py`**: Bridges Kotlin callbacks to Python (`init_phone_env`, `refresh_prices_local`, `run_full_analysis_local`, `get_route_b_vs_p7_comparison_local`, `run_daily_selection_local`, `execute_trade_local`, `correct_cash_local`, `import_config_local`). Includes pure-NumPy solvers matching desktop CVXPY `optimize_iv_ntz_portfolio` and `optimize_transaction_cost_portfolio`.
- **`SettingsDialog.kt`**: Manages local trading mode (`active_profit` / `cash_recovery`), optional LLM settings, manual cash / T+2 corrections, and local `market_monitor_config.json` import/export.
- **`NewsDialog.kt` / `SelectionStockDialog.kt` / `CommitteeAnalysisDialog.kt` / `TradeExecutionDialog.kt`**: Support local news cards, screened candidate details, searched symbol analysis, and trade execution recording.
- **`DynamicIslandManager.kt` / `DynamicIslandView.kt`**: Optional Android overlay for background refresh status and confirmed trigger alerts.

## Synchronization & Local Persistence
- **100% Local Storage**: Persists `market_monitor_config.json`, `accounts.db`, `market_data.db`, `resolved_snapshot.json`, `selection_cache.json`, `news_cache.json`, `ashare_allocation_state.json`, `behavioral_factor_state.json`, and `shadow_p7_*` files strictly inside app-private `files/` storage.
- **No Sensitive Data in VCS**: Personal configs, holdings, cash balances, API keys, and runtime state `.json` / `.db` files are excluded from Git and Gradle packaging (`copyPythonSources`).
