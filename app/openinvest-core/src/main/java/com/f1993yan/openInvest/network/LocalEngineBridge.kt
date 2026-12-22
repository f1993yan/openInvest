package com.f1993yan.openInvest.network

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import com.google.gson.Gson
import com.google.gson.reflect.TypeToken
import java.util.concurrent.Executors

object LocalEngineBridge {
    private const val TAG = "LocalEngineBridge"
    private const val PREFS_NAME = "open_invest_prefs"

    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val gson = Gson()
    private val initLock = Any()

    @Volatile
    private var envInitialized = false

    private fun normalizeTradingMode(value: String?): String {
        val text = value?.trim()?.lowercase().orEmpty()
        return when (text) {
            "cash_recovery", "cash", "现金回收", "主动避险", "risk_off", "bear", "defensive" -> "cash_recovery"
            else -> "active_profit"
        }
    }

    private fun ensurePythonStarted(context: Context): Python {
        val appCtx = context.applicationContext
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(appCtx))
        }
        return Python.getInstance()
    }

    /**
     * Ensures Chaquopy Python and `phone_engine` environment are initialized.
     * Pass `force = true` after changing settings (trading mode, decision mode, LLM key/model).
     */
    fun ensureInitialized(context: Context, force: Boolean = false) {
        synchronized(initLock) {
            if (envInitialized && !force) return
            val appCtx = context.applicationContext
            val py = ensurePythonStarted(appCtx)
            val prefs = appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val tradingMode = normalizeTradingMode(prefs.getString("trading_mode", "active_profit"))
            val decisionMode = prefs.getString("decision_mode", "algorithm_only") ?: "algorithm_only"
            val apiKey = prefs.getString("llm_api_key", "") ?: ""
            val model = prefs.getString("llm_model", "gemini-2.5-pro") ?: "gemini-2.5-pro"
            val baseUrl = prefs.getString("llm_base_url", "") ?: ""

            val engine = py.getModule("phone_engine")
            engine.callAttr(
                "init_phone_env",
                appCtx.filesDir.absolutePath,
                tradingMode,
                decisionMode,
                apiKey,
                model,
                baseUrl
            )
            envInitialized = true
            Log.d(TAG, "phone_engine initialized at ${appCtx.filesDir.absolutePath} (mode=$decisionMode, trading=$tradingMode)")
        }
    }

    /**
     * Re-initializes `phone_engine` asynchronously on the single Python worker thread
     * so settings changes serialize cleanly with in-flight Python tasks.
     */
    fun reinitialize(context: Context, onResult: (Result<Unit>) -> Unit = {}) {
        val appCtx = context.applicationContext
        executor.execute {
            try {
                ensureInitialized(appCtx, force = true)
                postMain(onResult, Result.success(Unit))
            } catch (e: Exception) {
                Log.e(TAG, "LocalEngineBridge reinitialize failed", e)
                postMain(onResult, Result.failure(e))
            }
        }
    }

    private fun <T> postMain(callback: (Result<T>) -> Unit, result: Result<T>) {
        mainHandler.post { callback(result) }
    }

    private fun <T> runEngineTask(
        context: Context,
        callback: (Result<T>) -> Unit,
        block: (com.chaquo.python.PyObject) -> T
    ) {
        val appCtx = context.applicationContext
        executor.execute {
            try {
                ensureInitialized(appCtx)
                val engine = Python.getInstance().getModule("phone_engine")
                val value = block(engine)
                postMain(callback, Result.success(value))
            } catch (e: Exception) {
                Log.e(TAG, "LocalEngineBridge task failed", e)
                postMain(callback, Result.failure(e))
            }
        }
    }

    fun refreshPrices(context: Context, onResult: (Result<LocalRefreshResult>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("refresh_prices_local").toString()
            val parsed = gson.fromJson(rawJson, LocalRefreshResult::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "本地价格刷新失败")
            }
            parsed
        }
    }

    fun runFullAnalysis(context: Context, onResult: (Result<LocalRefreshResult>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("run_full_analysis_local").toString()
            val parsed = gson.fromJson(rawJson, LocalRefreshResult::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "本地全量分析失败")
            }
            parsed
        }
    }

    fun runSingleAnalysis(
        context: Context,
        symbol: String,
        name: String = "",
        market: String = "a",
        sector: String = "",
        industry: String = "",
        onResult: (Result<CommitteeStatusResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr(
                "run_single_analysis_local",
                symbol,
                name,
                market,
                sector,
                industry
            ).toString()
            parseCommitteeJsonToStatus(symbol, rawJson)
        }
    }

    fun parseCommitteeJsonToStatus(symbol: String, jsonResult: String): CommitteeStatusResponse {
        val mapType = object : TypeToken<Map<String, Any>>() {}.type
        val map = gson.fromJson<Map<String, Any>>(jsonResult, mapType)
        val success = map["success"] as? Boolean ?: false
        if (!success) {
            throw IllegalStateException(map["error"] as? String ?: "本地分析失败")
        }
        val resolvedSymbol = (map["symbol"] as? String)?.ifBlank { symbol } ?: symbol
        val symbolSummary = mapOf<String, Any?>(
            "verdict" to map["verdict"],
            "suggested_alloc_cny" to (map["suggested_alloc_cny"] ?: 0.0),
            "cio_memo" to map["cio_memo"],
            "macro_view" to map["macro_view"],
            "quant_view" to map["quant_view"],
            "risk_view" to map["risk_view"],
            "market_data" to map["market_data"],
            "regime" to map["regime"],
            "fundamental_model" to map["fundamental_model"],
            "fundamental_score" to (map["fundamental_score"] ?: 50.0),
            "fundamental_coverage" to (map["fundamental_coverage"] ?: 0.0),
            "fundamental_anchor_multiplier" to (map["fundamental_anchor_multiplier"] ?: 1.0),
            "entry_exit_points" to map["entry_exit_points"],
            "position_exit_policy" to map["position_exit_policy"],
            "right_side_trend_gate" to map["right_side_trend_gate"],
            "optimizer_review" to map["optimizer_review"],
            "decision_mode" to map["decision_mode"],
            "decision_synthesis" to map["decision_synthesis"],
            "behavioral_factor" to map["behavioral_factor"],
            "hk_spatio_factor" to map["hk_spatio_factor"],
            "portfolio_optimizer" to map["portfolio_optimizer"],
            "price_info" to map["price_info"]
        )

        return CommitteeStatusResponse(
            task_id = "local_task_${System.currentTimeMillis()}",
            status = "done",
            phase = "done",
            started_at = "",
            ended_at = null,
            error = null,
            progress = 1.0,
            output = (map["formatted_recommendation"] as? String) ?: (map["cio_memo"] as? String),
            verdict = map["verdict"] as? String,
            symbols = listOf(resolvedSymbol),
            debate_summary = map["debate_summary"] as? String,
            final_verdicts = map["verdict"]?.let {
                mapOf(resolvedSymbol to mapOf("verdict" to it, "suggested_alloc_cny" to (map["suggested_alloc_cny"] ?: 0.0)))
            },
            events = listOf(mapOf("message" to "本地分析完成")),
            result = mapOf("by_asset" to mapOf(resolvedSymbol to symbolSummary)),
            rawJsonResult = jsonResult
        )
    }

    fun runDailySelection(
        context: Context,
        maxNews: Int = 25,
        maxStocks: Int = 12,
        onResult: (Result<DailySelectionResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("run_daily_selection_local", maxNews, maxStocks).toString()
            gson.fromJson(rawJson, DailySelectionResponse::class.java)
        }
    }

    fun fetchNews(context: Context, onResult: (Result<WeekendNewsResponse>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("fetch_news_local").toString()
            gson.fromJson(rawJson, WeekendNewsResponse::class.java)
        }
    }

    fun searchSymbol(context: Context, query: String, onResult: (Result<List<SymbolSearchItem>>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("search_symbol_local", query).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val listJson = gson.toJson(map["results"] ?: emptyList<Any>())
            val listType = object : TypeToken<List<SymbolSearchItem>>() {}.type
            gson.fromJson<List<SymbolSearchItem>>(listJson, listType) ?: emptyList()
        }
    }

    fun addToWatchlist(
        context: Context,
        symbol: String,
        name: String,
        sector: String = "",
        market: String = "",
        opId: String = "",
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("add_to_watchlist_local", symbol, name, sector, market, opId).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "添加关注失败")
            }
            map["message"] as? String ?: "已加入关注列表"
        }
    }

    fun deleteFromWatchlist(
        context: Context,
        symbol: String,
        opId: String = "",
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("delete_from_watchlist_local", symbol, opId).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "删除关注失败")
            }
            map["message"] as? String ?: "已删除关注"
        }
    }

    fun updateHolding(
        context: Context,
        symbol: String,
        units: Double,
        avgCost: Double,
        isTrackingOnly: Boolean,
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("update_holding_local", symbol, units, avgCost, isTrackingOnly).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "更新持仓失败")
            }
            map["message"] as? String ?: "持仓数据更新成功"
        }
    }

    fun executeTrade(
        context: Context,
        symbol: String,
        direction: String,
        units: Double,
        price: Double,
        note: String = "",
        market: String = "",
        opId: String = "",
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr(
                "execute_trade_local",
                symbol,
                direction,
                units,
                price,
                note,
                market,
                opId
            ).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "本地记账失败")
            }
            map["message"] as? String ?: "本地记账成功"
        }
    }

    fun correctCash(
        context: Context,
        cash: Double,
        t2PendingCash: Double?,
        opId: String = "",
        baseAccountVersion: Int? = null,
        expectedServerId: String = "",
        expectedLedgerEpoch: String = "",
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr(
                "correct_cash_local",
                cash,
                t2PendingCash,
                opId,
                baseAccountVersion,
                expectedServerId,
                expectedLedgerEpoch
            ).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "修正现金失败")
            }
            map["message"] as? String ?: "可用现金/待交收现金修正成功"
        }
    }

    fun releaseT2Cash(
        context: Context,
        opId: String = "",
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("release_t2_cash_local", opId).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "释放T+2资金失败")
            }
            map["message"] as? String ?: "T+2 资金释放已处理"
        }
    }

    fun importConfig(context: Context, jsonContent: String, onResult: (Result<String>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("import_config_local", jsonContent).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            val success = map["success"] as? Boolean ?: false
            if (!success) {
                throw IllegalStateException(map["error"] as? String ?: "导入配置失败")
            }
            map["message"] as? String ?: "本地配置导入成功"
        }
    }

    fun exportConfig(context: Context, onResult: (Result<String>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            engine.callAttr("export_config_local").toString()
        }
    }

    fun getRouteBVsP7Comparison(
        context: Context,
        onResult: (Result<RouteBVsP7ComparisonResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("get_route_b_vs_p7_comparison_local").toString()
            val parsed = gson.fromJson(rawJson, RouteBVsP7ComparisonResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "读取路线B与P7对比失败")
            }
            parsed
        }
    }

    fun clearCache(context: Context, retentionMonths: Int, onResult: (Result<ConfigResponse>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("clear_cache_local", retentionMonths).toString()
            gson.fromJson(rawJson, ConfigResponse::class.java)
        }
    }

    fun getSyncState(context: Context, onResult: (Result<LocalSyncStateResponse>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("get_sync_state_local").toString()
            val parsed = gson.fromJson(rawJson, LocalSyncStateResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "读取本地同步状态失败")
            }
            parsed
        }
    }

    fun clearSyncMetadata(
        context: Context,
        purgeOutbox: Boolean = false,
        onResult: (Result<Boolean>) -> Unit = {}
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("clear_sync_metadata_local", purgeOutbox).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            map["success"] as? Boolean ?: false
        }
    }

    fun installDesktopSyncSnapshot(
        context: Context,
        snapshotJson: String,
        onResult: (Result<LocalSyncApplyResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("install_desktop_sync_snapshot_local", snapshotJson).toString()
            val parsed = gson.fromJson(rawJson, LocalSyncApplyResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "安装桌面全量账本快照失败")
            }
            parsed
        }
    }

    fun applyDesktopSyncEvents(
        context: Context,
        pullJson: String,
        onResult: (Result<LocalSyncApplyResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("apply_desktop_sync_events_local", pullJson).toString()
            val parsed = gson.fromJson(rawJson, LocalSyncApplyResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "应用桌面增量同步事件失败")
            }
            parsed
        }
    }

    fun updateSyncDeviceRole(
        context: Context,
        role: String,
        onResult: (Result<Boolean>) -> Unit = {}
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("update_sync_device_role_local", role).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            map["success"] as? Boolean ?: false
        }
    }

    fun installDesktopStrategyMirror(
        context: Context,
        mirrorJson: String,
        onResult: (Result<String>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("install_desktop_strategy_mirror_local", mirrorJson).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            if (map["success"] as? Boolean != true) {
                throw IllegalStateException(map["error"] as? String ?: "安装桌面策略镜像失败")
            }
            map["mirror_hash"] as? String ?: ""
        }
    }

    fun getPendingOutbox(context: Context, onResult: (Result<OutboxSummaryResponse>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("get_pending_outbox_local").toString()
            val parsed = gson.fromJson(rawJson, OutboxSummaryResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "读取本地待同步队列失败")
            }
            parsed
        }
    }

    fun markOutboxPushResults(
        context: Context,
        pushResponseJson: String,
        expectedServerId: String = "",
        expectedLedgerEpoch: String = "",
        onResult: (Result<OutboxMarkResultResponse>) -> Unit
    ) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr(
                "mark_outbox_push_results_local",
                pushResponseJson,
                expectedServerId,
                expectedLedgerEpoch
            ).toString()
            val parsed = gson.fromJson(rawJson, OutboxMarkResultResponse::class.java)
            if (!parsed.success) {
                throw IllegalStateException(parsed.error ?: "更新推送确认状态失败")
            }
            parsed
        }
    }

    fun dismissOutboxOp(context: Context, opId: String, onResult: (Result<Boolean>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("dismiss_outbox_op_local", opId).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            if (map["success"] as? Boolean != true) {
                throw IllegalStateException(map["error"] as? String ?: "移除离线操作失败")
            }
            map["deleted"] as? Boolean ?: false
        }
    }

    fun retryOutboxOp(context: Context, opId: String, onResult: (Result<Boolean>) -> Unit) {
        runEngineTask(context, onResult) { engine ->
            val rawJson = engine.callAttr("retry_outbox_op_local", opId).toString()
            val mapType = object : TypeToken<Map<String, Any>>() {}.type
            val map = gson.fromJson<Map<String, Any>>(rawJson, mapType)
            if (map["success"] as? Boolean != true) {
                throw IllegalStateException(map["error"] as? String ?: "重试离线操作失败")
            }
            map["requeued"] as? Boolean ?: false
        }
    }
}
