package com.f1993yan.openInvest

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Binder
import android.os.Build
import android.os.IBinder
import android.util.Log
import com.f1993yan.openInvest.network.ConfirmedAlert
import com.f1993yan.openInvest.network.DailySelectionResponse
import com.f1993yan.openInvest.network.LocalEngineBridge
import com.f1993yan.openInvest.network.SnapshotResponse
import com.f1993yan.openInvest.network.SyncClient
import com.f1993yan.openInvest.network.WeekendNewsResponse
import com.google.gson.Gson
import kotlinx.coroutines.*
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

class AutoRefreshService : Service() {
    companion object {
        private const val TAG = "AutoRefreshService"
        private const val NOTIFICATION_ID = 19932026
        private const val PREFS_NAME = "open_invest_prefs"
        private const val KEY_LAST_SELECTION_SLOT = "last_selection_slot"

        const val PRICE_REFRESH_INTERVAL_MS = 3 * 60 * 1000L // 3 minutes
        const val SCHEDULE_CHECK_INTERVAL_MS = 30 * 1000L   // 30 seconds

        const val ACTION_START_OR_SYNC = "com.f1993yan.openInvest.ACTION_START_OR_SYNC"
        const val ACTION_REFRESH_PRICES_NOW = "com.f1993yan.openInvest.ACTION_REFRESH_PRICES_NOW"
        const val ACTION_RUN_SELECTION_NOW = "com.f1993yan.openInvest.ACTION_RUN_SELECTION_NOW"

        private val SHANGHAI_ZONE: ZoneId = ZoneId.of("Asia/Shanghai")
        private val DATE_FMT: DateTimeFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd")
        private val TIME_FMT: DateTimeFormatter = DateTimeFormatter.ofPattern("HH:mm")

        var isRunning = false
            private set

        var instance: AutoRefreshService? = null
            private set

        private val listeners = mutableListOf<RefreshListener>()

        fun registerListener(listener: RefreshListener) {
            synchronized(listeners) {
                if (!listeners.contains(listener)) {
                    listeners.add(listener)
                }
            }
        }

        fun unregisterListener(listener: RefreshListener) {
            synchronized(listeners) {
                listeners.remove(listener)
            }
        }

        private fun notifySnapshotUpdated(snap: SnapshotResponse) {
            synchronized(listeners) {
                listeners.forEach { it.onSnapshotUpdated(snap) }
            }
        }

        private fun notifySelectionUpdated(sel: DailySelectionResponse) {
            synchronized(listeners) {
                listeners.forEach { it.onSelectionUpdated(sel) }
            }
        }

        @Suppress("unused")
        fun notifyNewsUpdated(news: WeekendNewsResponse) {
            synchronized(listeners) {
                listeners.forEach { it.onNewsUpdated(news) }
            }
        }
    }

    private val binder = LocalBinder()
    private val serviceJob = SupervisorJob()
    private val serviceScope = CoroutineScope(Dispatchers.Main + serviceJob)
    private val gson = Gson()
    private var priceRefreshJob: Job? = null
    private var selectionScheduleJob: Job? = null

    @Volatile
    private var isPriceRefreshing = false

    @Volatile
    private var isFullAnalysisRunning = false

    @Volatile
    private var isSelectionRunning = false

    private var refreshCycleCount = 0

    inner class LocalBinder : Binder() {
        fun getService(): AutoRefreshService = this@AutoRefreshService
    }

    interface RefreshListener {
        fun onSnapshotUpdated(snap: SnapshotResponse)
        fun onSelectionUpdated(sel: DailySelectionResponse)
        fun onNewsUpdated(news: WeekendNewsResponse)
    }

    override fun onCreate() {
        super.onCreate()
        Log.d(TAG, "Service onCreate - initializing pure local engine")
        isRunning = true
        instance = this

        DynamicIslandManager.init(this)
        try {
            LocalEngineBridge.ensureInitialized(this)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to initialize LocalEngineBridge in service", e)
        }

        val notification = buildOngoingNotification("本地服务已就绪 · 每3分钟更新价格 · 12:00/15:00选股")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }

        DynamicIslandManager.showMonitoring(this)
        startPriceLoop()
        startSelectionScheduleLoop()
        val syncSt = SyncClient.getStatus(this)
        if (syncSt.paired && syncSt.syncEnabled) {
            SyncClient.startRealtimeStream(applicationContext) { snap ->
                notifySnapshotUpdated(snap)
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_START_OR_SYNC
        Log.d(TAG, "Service onStartCommand action=$action")

        if (priceRefreshJob == null || priceRefreshJob?.isActive != true) {
            startPriceLoop()
        }
        if (selectionScheduleJob == null || selectionScheduleJob?.isActive != true) {
            startSelectionScheduleLoop()
        }
        val syncSt = SyncClient.getStatus(this)
        if (syncSt.paired && syncSt.syncEnabled) {
            SyncClient.startRealtimeStream(applicationContext) { snap ->
                notifySnapshotUpdated(snap)
            }
        }

        when (action) {
            ACTION_REFRESH_PRICES_NOW -> executeLocalPriceRefresh()
            ACTION_RUN_SELECTION_NOW -> executeLocalSelection(slotTag = null)
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder {
        Log.d(TAG, "Service onBind")
        return binder
    }

    override fun onDestroy() {
        super.onDestroy()
        Log.d(TAG, "Service onDestroy - stopping local schedulers")
        instance = null
        isRunning = false
        priceRefreshJob?.cancel()
        selectionScheduleJob?.cancel()
        SyncClient.stopRealtimeStream()
        DynamicIslandManager.hide()
        stopForeground(STOP_FOREGROUND_REMOVE)
        serviceJob.cancel()
    }

    fun updateForegroundNotification(statusText: String) {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.notify(NOTIFICATION_ID, buildOngoingNotification(statusText))
    }

    private fun buildOngoingNotification(contentText: String): Notification {
        val channelId = "miui_focus_island_channel"
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                channelId,
                "OpenInvest 本地行情与选股服务",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "每3分钟本地刷新标的价格，每日12:00与15:00自动本地选股"
                lockscreenVisibility = Notification.VISIBILITY_SECRET
            }
            val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            manager.createNotificationChannel(channel)
        }

        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, channelId)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }

        builder.setSmallIcon(R.drawable.deepseek_whale)
            .setContentTitle("OpenInvest 本地引擎运行中")
            .setContentText(contentText)
            .setOngoing(true)
            .setCategory(Notification.CATEGORY_SERVICE)
            .setVisibility(Notification.VISIBILITY_SECRET)

        return builder.build()
    }

    private fun startPriceLoop() {
        priceRefreshJob?.cancel()
        priceRefreshJob = serviceScope.launch {
            Log.d(TAG, "Starting 3-minute local price refresh loop")
            // Run an initial refresh shortly after service starts, then every 3 minutes
            delay(1500L)
            while (isActive) {
                executeLocalPriceRefresh()
                delay(PRICE_REFRESH_INTERVAL_MS)
            }
        }
    }

    private fun startSelectionScheduleLoop() {
        selectionScheduleJob?.cancel()
        selectionScheduleJob = serviceScope.launch {
            Log.d(TAG, "Starting daily 12:00 & 15:00 (Asia/Shanghai) local stock selection scheduler")
            while (isActive) {
                val now = ZonedDateTime.now(SHANGHAI_ZONE)
                val slotTag = currentScheduledSlotTag(now)
                if (slotTag != null) {
                    val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    val lastSlot = prefs.getString(KEY_LAST_SELECTION_SLOT, "")
                    if (lastSlot != slotTag && !isSelectionRunning) {
                        Log.i(TAG, "Scheduled stock selection triggered for slot $slotTag")
                        executeLocalSelection(slotTag = slotTag)
                    }
                }
                delay(SCHEDULE_CHECK_INTERVAL_MS)
            }
        }
    }

    /**
     * Returns "YYYY-MM-DD_12" during [12:00, 12:15) or "YYYY-MM-DD_15" during [15:00, 15:15)
     * in Asia/Shanghai timezone, otherwise null.
     */
    private fun currentScheduledSlotTag(now: ZonedDateTime): String? {
        val hour = now.hour
        val minute = now.minute
        val dateStr = now.format(DATE_FMT)
        return when {
            hour == 12 && minute in 0..14 -> "${dateStr}_12"
            hour == 15 && minute in 0..14 -> "${dateStr}_15"
            else -> null
        }
    }

    private fun isAShareTradingHours(now: ZonedDateTime): Boolean {
        val day = now.dayOfWeek.value // 1=Mon .. 7=Sun
        if (day > 5) return false
        val hhmm = now.hour * 100 + now.minute
        return (hhmm in 930..1135) || (hhmm in 1300..1505)
    }

    private fun executeLocalPriceRefresh() {
        if (isPriceRefreshing) {
            Log.d(TAG, "Local price refresh already in progress, skipping")
            return
        }
        isPriceRefreshing = true
        refreshCycleCount += 1
        val cycleIndex = refreshCycleCount
        SyncClient.syncIfEnabled(this) { syncRes ->
            syncRes.getOrNull()?.let { outcome ->
                val syncedSnap = outcome.snapshot
                if (outcome.updated && syncedSnap != null) {
                    notifySnapshotUpdated(syncedSnap)
                }
            }
            LocalEngineBridge.refreshPrices(this) { result ->
                isPriceRefreshing = false
                result.fold(
                    onSuccess = { refreshRes ->
                        val snap = refreshRes.snapshot
                        if (snap != null) {
                            notifySnapshotUpdated(snap)
                        }
                        val nowDt = ZonedDateTime.now(SHANGHAI_ZONE)
                        val nowLabel = nowDt.format(TIME_FMT)
                        updateForegroundNotification("行情已更新 $nowLabel · 每3分钟刷新 · 12:00/15:00选股")
                        handleConfirmedAlerts(refreshRes.confirmed_alerts.orEmpty())
                        Log.d(TAG, "3-minute local price refresh completed at $nowLabel (cycle=$cycleIndex)")

                        // Every 5th 3-minute cycle (~15 min) during A-share trading hours,
                        // update Route B allocation plan and isolated Shadow P7 tracker.
                        if (cycleIndex % 5 == 0 && isAShareTradingHours(nowDt) && !isFullAnalysisRunning) {
                            executePeriodicFullAnalysis()
                        }
                    },
                    onFailure = { err ->
                        Log.w(TAG, "Local price refresh failed: ${err.message}")
                    }
                )
            }
        }
    }

    private fun executePeriodicFullAnalysis() {
        if (isFullAnalysisRunning) return
        isFullAnalysisRunning = true
        LocalEngineBridge.runFullAnalysis(this) { result ->
            isFullAnalysisRunning = false
            result.fold(
                onSuccess = { res ->
                    res.snapshot?.let { snap ->
                        notifySnapshotUpdated(snap)
                    }
                    handleConfirmedAlerts(res.confirmed_alerts.orEmpty())
                    res.shadow_alert?.takeIf { it.isNotBlank() }?.let { alertMsg ->
                        showNotification(this, "路线B vs P7 对照提醒", alertMsg)
                    }
                },
                onFailure = { err ->
                    Log.w(TAG, "Background Route B / Shadow P7 round failed: ${err.message}")
                }
            )
        }
    }

    private fun executeLocalSelection(slotTag: String?) {
        if (isSelectionRunning) {
            Log.d(TAG, "Local stock selection already running, skipping")
            return
        }
        isSelectionRunning = true
        updateForegroundNotification("正在本地执行智能选股...")
        LocalEngineBridge.runDailySelection(this) { result ->
            isSelectionRunning = false
            result.fold(
                onSuccess = { sel ->
                    if (slotTag != null) {
                        getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                            .edit()
                            .putString(KEY_LAST_SELECTION_SLOT, slotTag)
                            .apply()
                    }
                    saveLocalFile(this, "selection_cache.json", gson.toJson(sel))
                    notifySelectionUpdated(sel)
                    val count = sel.stocks?.size ?: 0
                    val topName = sel.stocks?.firstOrNull()?.let { it.name ?: it.symbol } ?: ""
                    val nowLabel = ZonedDateTime.now(SHANGHAI_ZONE).format(TIME_FMT)
                    updateForegroundNotification("选股完成 $nowLabel (${count}只) · 每3分钟刷新价格")
                    val summary = if (count > 0) "选出 $count 只候选标的，首选: $topName" else "本轮未筛选出高分候选标的"
                    showNotification(this, "本地每日选股完成 ($nowLabel)", summary)
                    Log.i(TAG, "Local daily selection completed: $summary")
                },
                onFailure = { err ->
                    Log.e(TAG, "Local daily selection failed: ${err.message}", err)
                    val nowLabel = ZonedDateTime.now(SHANGHAI_ZONE).format(TIME_FMT)
                    updateForegroundNotification("行情监控中 ($nowLabel) · 每3分钟刷新 · 12:00/15:00选股")
                }
            )
        }
    }

    private fun handleConfirmedAlerts(alerts: List<ConfirmedAlert>) {
        alerts.forEach { alert ->
            val triggerDetails = alert.triggers?.joinToString(", ") { t ->
                val kind = t.kind ?: ""
                val level = t.level ?: 0.0
                val label = when (kind) {
                    "cost_stop_loss" -> "成本止损"
                    "position_stop" -> "持仓纪律止损"
                    "stop_loss" -> "技术止损"
                    "take_profit" -> "估算止盈"
                    "take_profit_1" -> "第一止盈"
                    "take_profit_2" -> "第二止盈"
                    "trim" -> "减仓"
                    "buy_pullback" -> "回调买入"
                    "buy_breakout" -> "突破买入"
                    "reentry" -> "重新入场"
                    else -> kind
                }
                "$label@$level"
            }.orEmpty()
            val sideText = alert.matched_sides?.joinToString("/")?.uppercase().orEmpty()
            showNotification(
                this,
                "交易信号触发: ${alert.name} (${alert.symbol})",
                "当前价 ${alert.current_price} 触发 $sideText: $triggerDetails"
            )
        }
    }
}
