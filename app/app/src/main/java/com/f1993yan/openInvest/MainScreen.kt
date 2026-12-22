package com.f1993yan.openInvest

import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.widget.Toast
import androidx.compose.animation.core.*
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.material3.pulltorefresh.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import com.f1993yan.openInvest.network.*
import com.f1993yan.openInvest.ui.theme.*
import com.google.gson.Gson
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private val STATE_PRIORITY = mapOf(
    "action_required" to 0,
    "trigger_confirmed" to 1,
    "watch_trigger" to 2,
    "candidate" to 3,
    "monitoring" to 4,
    "factor_unavailable" to 5,
    "blocked" to 6,
    "error" to 7
)

private val VERDICT_PRIORITY = mapOf(
    "SELL" to 0,
    "TRIM" to 1,
    "BUY" to 2,
    "ACCUMULATE" to 3,
    "HOLD" to 4,
    "WAIT" to 5
)

private val executionOrderComparator = Comparator<HoldingRow> { a, b ->
    val stateA = STATE_PRIORITY[a.state] ?: 99
    val stateB = STATE_PRIORITY[b.state] ?: 99
    if (stateA != stateB) return@Comparator stateA.compareTo(stateB)

    val statusAStr = a.operation?.status ?: a.state
    val statusBStr = b.operation?.status ?: b.state
    val statusA = STATE_PRIORITY[statusAStr] ?: 99
    val statusB = STATE_PRIORITY[statusBStr] ?: 99
    if (statusA != statusB) return@Comparator statusA.compareTo(statusB)

    val confA = if (a.operation?.confirmed == true) 1 else 0
    val confB = if (b.operation?.confirmed == true) 1 else 0
    if (confA != confB) return@Comparator confB.compareTo(confA)

    val alertA = a.operation?.alert_score ?: 0.0
    val alertB = b.operation?.alert_score ?: 0.0
    if (alertA != alertB) return@Comparator alertB.compareTo(alertA)

    val verdA = VERDICT_PRIORITY[a.operation?.verdict?.uppercase()] ?: 99
    val verdB = VERDICT_PRIORITY[b.operation?.verdict?.uppercase()] ?: 99
    if (verdA != verdB) return@Comparator verdA.compareTo(verdB)

    val allocA = a.operation?.suggested_alloc_cny ?: 0.0
    val allocB = b.operation?.suggested_alloc_cny ?: 0.0
    if (allocA != allocB) return@Comparator allocB.compareTo(allocA)

    val changeA = Math.abs(a.price.change_pct)
    val changeB = Math.abs(b.price.change_pct)
    if (changeA != changeB) return@Comparator changeB.compareTo(changeA)

    return@Comparator a.symbol.compareTo(b.symbol)
}

@Composable
fun MainScreen(modifier: Modifier = Modifier) {
    val context = LocalContext.current
    val gson = remember { Gson() }
    var snapshot by remember {
        mutableStateOf<SnapshotResponse?>(
            readLocalFile(context, "resolved_snapshot.json")?.let { jsonStr ->
                try {
                    gson.fromJson(jsonStr, SnapshotResponse::class.java)
                } catch (e: Exception) {
                    Log.e("MainScreen", "Failed to parse cached resolved snapshot", e)
                    null
                }
            }
        )
    }
    var showReleaseT2Confirm by remember { mutableStateOf(false) }
    var displayCashTarget by remember(snapshot?.cash_cny) { mutableStateOf(snapshot?.cash_cny ?: 0.0) }
    var displayT2Target by remember(snapshot?.t2_pending_cash_cny) { mutableStateOf(snapshot?.t2_pending_cash_cny ?: 0.0) }

    val animatedCash by animateFloatAsState(
        targetValue = displayCashTarget.toFloat(),
        animationSpec = tween(durationMillis = 1000)
    )
    val animatedT2 by animateFloatAsState(
        targetValue = displayT2Target.toFloat(),
        animationSpec = tween(durationMillis = 1000)
    )
    var selection by remember {
        mutableStateOf<DailySelectionResponse?>(
            readLocalFile(context, "selection_cache.json")?.let { jsonStr ->
                try {
                    gson.fromJson(jsonStr, DailySelectionResponse::class.java)
                } catch (e: Exception) {
                    Log.e("MainScreen", "Failed to parse cached selection", e)
                    null
                }
            }
        )
    }
    var news by remember {
        mutableStateOf<WeekendNewsResponse?>(
            readLocalFile(context, "news_cache.json")?.let { jsonStr ->
                try {
                    gson.fromJson(jsonStr, WeekendNewsResponse::class.java)
                } catch (e: Exception) {
                    null
                }
            }
        )
    }
    var isLoading by remember { mutableStateOf(false) }
    var isSelectionRunning by remember { mutableStateOf(false) }
    var isCommitteeUpdated by remember { mutableStateOf(false) }

    // Trade execution states from Swipe Actions
    var activeTradeSymbol by remember { mutableStateOf<String?>(null) }
    var activeTradeRow by remember { mutableStateOf<HoldingRow?>(null) }
    var activeTradeVerdict by remember { mutableStateOf<String?>(null) }
    var activeTradeSuggestedAlloc by remember { mutableStateOf<Double>(0.0) }

    var searchQuery by remember { mutableStateOf("") }
    var showSettings by remember { mutableStateOf(false) }
    var showNews by remember { mutableStateOf(false) }
    var showRouteBComparison by remember { mutableStateOf(false) }
    var selectedSelectionStock by remember { mutableStateOf<SelectionStock?>(null) }
    var activeCommitteeSymbol by remember { mutableStateOf<String?>(null) }
    var activeCommitteeRow by remember { mutableStateOf<HoldingRow?>(null) }

    var deleteConfirmSymbol by remember { mutableStateOf<String?>(null) }
    var deleteConfirmName by remember { mutableStateOf<String?>(null) }
    var outboxSummary by remember { mutableStateOf<OutboxSummaryResponse?>(null) }

    val refreshOutbox: () -> Unit = {
        LocalEngineBridge.getPendingOutbox(context) { res ->
            res.getOrNull()?.let { summary ->
                outboxSummary = summary
            }
        }
    }

    val coroutineScope = rememberCoroutineScope()

    LaunchedEffect(snapshot) {
        refreshOutbox()
        while (true) {
            val pendingSymbol = MainActivity.pendingTradeSymbol
            if (pendingSymbol != null) {
                val pendingVerdict = MainActivity.pendingTradeVerdict ?: "BUY"
                val pendingAlloc = MainActivity.pendingTradeSuggestedAlloc
                MainActivity.pendingTradeSymbol = null
                MainActivity.pendingTradeVerdict = null
                MainActivity.pendingTradeSuggestedAlloc = 0.0

                val st = SyncClient.getStatus(context)
                if (st.paired && !st.canPushWrites) {
                    Toast.makeText(context, "当前已配对桌面端（只读镜像），请在桌面端执行交易", Toast.LENGTH_SHORT).show()
                } else {
                    val matchingRow = snapshot?.rows?.find { it.symbol.equals(pendingSymbol, ignoreCase = true) }
                        ?: HoldingRow(
                            symbol = pendingSymbol,
                            name = pendingSymbol,
                            market = if (pendingSymbol.length == 5) "hk" else "a",
                            price = HoldingRowPrice(current = 0.0, prev_close = 0.0, change_pct = 0.0),
                            units = 0.0,
                            cost = 0.0,
                            position_pct = 0.0,
                            target_position_pct = 0.0,
                            is_holding = false,
                            min_lot_size = 100,
                            state = "monitoring"
                        )

                    activeTradeSymbol = pendingSymbol
                    activeTradeRow = matchingRow
                    activeTradeVerdict = pendingVerdict
                    activeTradeSuggestedAlloc = pendingAlloc
                }
            }
            delay(500)
        }
    }

    fun handleConfirmedAlerts(alerts: List<ConfirmedAlert>) {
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
                context,
                "交易信号触发: ${alert.name} (${alert.symbol})",
                "当前价 ${alert.current_price} 触发 $sideText: $triggerDetails"
            )
        }
    }

    val refreshData: () -> Unit = {
        isLoading = true
        SyncClient.syncIfEnabled(context) { syncRes ->
            syncRes.getOrNull()?.let { outcome ->
                if (outcome.updated && outcome.snapshot != null) {
                    snapshot = outcome.snapshot
                }
            }
            LocalEngineBridge.refreshPrices(context) { priceRes ->
                priceRes.getOrNull()?.let { res ->
                    res.snapshot?.let { snap ->
                        snapshot = snap
                    }
                }
                // Run full local factor + portfolio optimizer + guards + snapshot calculation
                LocalEngineBridge.runFullAnalysis(context) { fullRes ->
                    isLoading = false
                    fullRes.fold(
                        onSuccess = { res ->
                            res.snapshot?.let { snap ->
                                snapshot = snap
                                isCommitteeUpdated = true
                            }
                            handleConfirmedAlerts(res.confirmed_alerts.orEmpty())
                            res.shadow_alert?.takeIf { it.isNotBlank() }?.let { alertMsg ->
                                showNotification(context, "路线B vs P7 对照提醒", alertMsg)
                            }
                        },
                        onFailure = { err ->
                            Toast.makeText(context, "本地刷新失败: ${err.message}", Toast.LENGTH_SHORT).show()
                        }
                    )
                    refreshOutbox()
                }
            }
        }
        if (news == null) {
            LocalEngineBridge.fetchNews(context) { newsRes ->
                newsRes.getOrNull()?.let { n ->
                    news = n
                    saveLocalFile(context, "news_cache.json", gson.toJson(n))
                }
            }
        }
    }

    val runSelectionNow: () -> Unit = {
        if (!isSelectionRunning) {
            isSelectionRunning = true
            LocalEngineBridge.runDailySelection(context) { res ->
                isSelectionRunning = false
                res.fold(
                    onSuccess = { sel ->
                        selection = sel
                        saveLocalFile(context, "selection_cache.json", gson.toJson(sel))
                        val count = sel.stocks?.size ?: 0
                        Toast.makeText(context, "本地选股完成：共 $count 只候选", Toast.LENGTH_SHORT).show()
                    },
                    onFailure = { err ->
                        Toast.makeText(context, "本地选股失败: ${err.message}", Toast.LENGTH_LONG).show()
                    }
                )
            }
        }
    }

    LaunchedEffect(Unit) {
        SyncClient.reconcilePairingState(context) {
            triggerRefreshService(context)
            refreshData()
        }
    }

    DisposableEffect(Unit) {
        val listener = object : AutoRefreshService.RefreshListener {
            override fun onSnapshotUpdated(snap: SnapshotResponse) {
                Handler(Looper.getMainLooper()).post {
                    snapshot = snap
                }
            }

            override fun onSelectionUpdated(sel: DailySelectionResponse) {
                Handler(Looper.getMainLooper()).post {
                    selection = sel
                    saveLocalFile(context, "selection_cache.json", gson.toJson(sel))
                }
            }

            override fun onNewsUpdated(n: WeekendNewsResponse) {
                Handler(Looper.getMainLooper()).post {
                    news = n
                    saveLocalFile(context, "news_cache.json", gson.toJson(n))
                }
            }
        }
        AutoRefreshService.registerListener(listener)
        onDispose {
            AutoRefreshService.unregisterListener(listener)
        }
    }

    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> {
                    val st = SyncClient.getStatus(context)
                    if (st.paired && st.syncEnabled) {
                        SyncClient.startRealtimeStream(context) { snap ->
                            Handler(Looper.getMainLooper()).post {
                                snapshot = snap
                                refreshOutbox()
                            }
                        }
                    }
                }
                Lifecycle.Event.ON_PAUSE -> {
                    if (!AutoRefreshService.isRunning) {
                        SyncClient.stopRealtimeStream()
                    }
                }
                else -> {}
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    val keyboardController = LocalSoftwareKeyboardController.current

    val onSearchSubmit = {
        val query = searchQuery.trim()
        if (query.isNotEmpty()) {
            keyboardController?.hide()
            val queryUpper = query.uppercase()
            val match = snapshot?.rows?.find {
                it.symbol.uppercase() == queryUpper || it.name.trim().lowercase() == query.lowercase()
            }
            if (match != null) {
                activeCommitteeSymbol = match.symbol
                activeCommitteeRow = match
            } else {
                val resolvingRow = HoldingRow(
                    symbol = queryUpper,
                    name = query,
                    market = "a",
                    state = "watch",
                    price = HoldingRowPrice(0.0, 0.0, 0.0, query),
                    _is_resolving = true
                )
                activeCommitteeSymbol = queryUpper
                activeCommitteeRow = resolvingRow
            }
        }
    }

    val infiniteTransition = rememberInfiniteTransition(label = "pulse")
    val dotAlpha by infiniteTransition.animateFloat(
        initialValue = 0.3f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 1000, easing = FastOutSlowInEasing),
            repeatMode = RepeatMode.Reverse
        ),
        label = "pulse_alpha"
    )

    Column(
        modifier = modifier
            .fillMaxSize()
            .background(SlateBackground)
    ) {
        // --- Top Bar ---
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .background(Color.White)
                .padding(horizontal = 16.dp, vertical = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    text = "Open",
                    fontSize = 20.sp,
                    fontWeight = FontWeight.ExtraBold,
                    color = IndigoPrimary
                )
                Text(
                    text = "Invest",
                    fontSize = 20.sp,
                    fontWeight = FontWeight.Bold,
                    color = TextPrimary
                )
                Spacer(modifier = Modifier.width(10.dp))

                val serviceActive = AutoRefreshService.isRunning
                val badgeBgColor = Color(0xFFECFDF5)
                val badgeTextColor = Color(0xFF047857)
                val dotColor = if (serviceActive) Color(0xFF10B981) else Color(0xFFF59E0B)
                val statusText = when {
                    isLoading -> "本地计算中"
                    serviceActive -> "本地 · 3m监控"
                    else -> "本地独立"
                }

                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier
                        .clip(RoundedCornerShape(50))
                        .background(badgeBgColor)
                        .border(0.5.dp, badgeTextColor.copy(alpha = 0.2f), RoundedCornerShape(50))
                        .padding(horizontal = 8.dp, vertical = 3.dp)
                ) {
                    Box(
                        modifier = Modifier
                            .size(6.dp)
                            .clip(RoundedCornerShape(50))
                            .graphicsLayer {
                                alpha = if (isLoading || serviceActive) dotAlpha else 1f
                            }
                            .background(dotColor)
                    )
                    Spacer(modifier = Modifier.width(4.dp))
                    Text(
                        text = statusText,
                        fontSize = 10.sp,
                        fontWeight = FontWeight.Bold,
                        color = badgeTextColor
                    )
                }
            }

            Row(verticalAlignment = Alignment.CenterVertically) {
                IconButton(
                    onClick = { showRouteBComparison = true },
                    modifier = Modifier.size(36.dp)
                ) {
                    Icon(
                        imageVector = Icons.Default.ShowChart,
                        contentDescription = "路线B与P7收益曲线及持仓差异",
                        tint = IndigoPrimary
                    )
                }
                IconButton(
                    onClick = {
                        showNews = true
                        LocalEngineBridge.fetchNews(context) { newsRes ->
                            newsRes.getOrNull()?.let { n ->
                                news = n
                                saveLocalFile(context, "news_cache.json", gson.toJson(n))
                            }
                        }
                    },
                    modifier = Modifier.size(36.dp)
                ) {
                    Icon(
                        imageVector = Icons.Default.Newspaper,
                        contentDescription = "本地热点新闻",
                        tint = IndigoPrimary
                    )
                }
                IconButton(
                    onClick = { showSettings = true },
                    modifier = Modifier.size(36.dp)
                ) {
                    Icon(
                        imageVector = Icons.Default.Settings,
                        contentDescription = "本地设置",
                        tint = TextSecondary
                    )
                }
            }
        }

        HorizontalDivider(color = SlateBorder, thickness = 1.dp)

        // --- Content Area ---
        Column(
            modifier = Modifier
                .weight(1f)
                .padding(horizontal = 16.dp)
        ) {
            Spacer(modifier = Modifier.height(12.dp))

            // --- Cash / Asset Summary Card ---
            snapshot?.let { snap ->
                Card(
                    modifier = Modifier.fillMaxWidth(),
                    colors = CardDefaults.cardColors(containerColor = Color.Transparent),
                    shape = RoundedCornerShape(16.dp),
                ) {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(
                                Brush.verticalGradient(
                                    listOf(DarkGradientStart, DarkGradientEnd)
                                )
                            )
                            .padding(16.dp)
                    ) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Column {
                                Text("总资产折算", fontSize = 11.sp, color = Color(0xFF94A3B8))
                                Spacer(modifier = Modifier.height(2.dp))
                                Text(
                                    "¥${String.format("%,.2f", snap.total_assets_cny)}",
                                    fontSize = 22.sp,
                                    fontWeight = FontWeight.ExtraBold,
                                    color = Color.White
                                )
                            }
                            Column(horizontalAlignment = Alignment.End) {
                                Text(
                                    text = if (animatedT2 > 0f) "可用 / T+2现金" else "可用现金",
                                    fontSize = 11.sp,
                                    color = Color(0xFF94A3B8)
                                )
                                Spacer(modifier = Modifier.height(2.dp))
                                Text(
                                    "¥${String.format("%,.2f", animatedCash.toDouble())}",
                                    fontSize = if (animatedT2 > 0f) 18.sp else 20.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = Color(0xFF34D399)
                                )
                                if (animatedT2 > 0f) {
                                    Spacer(modifier = Modifier.height(1.dp))
                                    val syncSt = SyncClient.getStatus(context)
                                    val isReadonlyMirror = syncSt.paired && !syncSt.canPushWrites
                                    Text(
                                        "T+2待收: ¥${String.format("%,.2f", animatedT2.toDouble())}",
                                        fontSize = 11.sp,
                                        fontWeight = FontWeight.Medium,
                                        color = Color(0xFFF87171),
                                        modifier = Modifier.clickable {
                                            if (isReadonlyMirror) {
                                                Toast.makeText(context, "当前已配对桌面端（只读镜像），T+2 交收以桌面端为准", Toast.LENGTH_SHORT).show()
                                            } else {
                                                showReleaseT2Confirm = true
                                            }
                                        }
                                    )
                                }
                            }
                        }

                        Spacer(modifier = Modifier.height(12.dp))

                        val cashRatio = if (snap.total_assets_cny > 0) (snap.cash_cny / snap.total_assets_cny).toFloat() else 0f
                        val usedCashRatio = 1f - cashRatio
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = "现金占比: ${String.format("%.1f", cashRatio * 100)}%",
                                fontSize = 11.sp,
                                color = Color(0xFF94A3B8)
                            )
                            Text(
                                text = "已投持仓: ${String.format("%.1f", usedCashRatio * 100)}%",
                                fontSize = 11.sp,
                                color = Color(0xFF94A3B8)
                            )
                        }
                        Spacer(modifier = Modifier.height(6.dp))
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(6.dp)
                                .clip(RoundedCornerShape(3.dp))
                                .background(Color(0xFF334155))
                        ) {
                            Box(
                                modifier = Modifier
                                    .fillMaxHeight()
                                    .fillMaxWidth(usedCashRatio.coerceIn(0f, 1f))
                                    .background(
                                        Brush.horizontalGradient(
                                            listOf(Color(0xFF6366F1), Color(0xFF06B6D4))
                                        )
                                    )
                            )
                        }
                    }
                }
            }

            // --- Phase 1B Mobile Outbox & Conflict Banner ---
            outboxSummary?.let { box ->
                if (box.pending_count > 0 || box.conflict_count > 0 || box.invalid_count > 0) {
                    Spacer(modifier = Modifier.height(8.dp))
                    val hasErr = (box.conflict_count + box.invalid_count) > 0
                    Card(
                        modifier = Modifier.fillMaxWidth(),
                        shape = RoundedCornerShape(10.dp),
                        colors = CardDefaults.cardColors(
                            containerColor = if (hasErr) Color(0xFFFEF2F2) else Color(0xFFEEF2FF)
                        ),
                        border = BorderStroke(1.dp, if (hasErr) Color(0xFFFECACA) else Color(0xFFC7D2FE))
                    ) {
                        Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp)) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(
                                    text = buildString {
                                        if (box.pending_count > 0) append("待推送桌面: ${box.pending_count} 条")
                                        if (hasErr) {
                                            if (box.pending_count > 0) append(" · ")
                                            append("同步冲突/异常: ${box.conflict_count + box.invalid_count} 条")
                                        }
                                    },
                                    fontSize = 12.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = if (hasErr) Color(0xFFB42318) else IndigoPrimary
                                )
                                if (box.pending_count > 0) {
                                    Text(
                                        text = "立即同步",
                                        fontSize = 11.sp,
                                        fontWeight = FontWeight.Bold,
                                        color = IndigoPrimary,
                                        modifier = Modifier.clickable {
                                            isLoading = true
                                            SyncClient.syncNow(context, forceSnapshot = false) { res ->
                                                refreshOutbox()
                                                refreshData()
                                                res.onFailure { err ->
                                                    Toast.makeText(context, err.message ?: "同步失败", Toast.LENGTH_LONG).show()
                                                }
                                            }
                                        }
                                    )
                                }
                            }
                            val bannerSyncStatus = SyncClient.getStatus(context)
                            val errItems = box.items.filter { it.status == "CONFLICT" || it.status == "INVALID" }
                            if (errItems.isNotEmpty()) {
                                Column(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .heightIn(max = 180.dp)
                                        .verticalScroll(rememberScrollState())
                                ) {
                                    errItems.forEach { item ->
                                        Spacer(modifier = Modifier.height(4.dp))
                                        Text(
                                            text = "${item.op_type} [${item.error_code}]: ${item.error_message}",
                                            fontSize = 11.sp,
                                            color = Color(0xFF7F1D1D)
                                        )
                                        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                                            if (bannerSyncStatus.paired && bannerSyncStatus.canPushWrites) {
                                                Text(
                                                    text = "按最新账本重试",
                                                    fontSize = 11.sp,
                                                    fontWeight = FontWeight.SemiBold,
                                                    color = IndigoPrimary,
                                                    modifier = Modifier.clickable {
                                                        LocalEngineBridge.retryOutboxOp(context, item.op_id) { res ->
                                                            res.fold(
                                                                onSuccess = { ok ->
                                                                    if (ok) {
                                                                        Toast.makeText(context, "已重新加入待推送队列", Toast.LENGTH_SHORT).show()
                                                                    } else {
                                                                        Toast.makeText(context, "未找到可重试的记录", Toast.LENGTH_SHORT).show()
                                                                    }
                                                                    refreshOutbox()
                                                                    refreshData()
                                                                },
                                                                onFailure = { err ->
                                                                    Toast.makeText(context, "重试失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                                }
                                                            )
                                                        }
                                                    }
                                                )
                                            }
                                            Text(
                                                text = "放弃并移除",
                                                fontSize = 11.sp,
                                                fontWeight = FontWeight.SemiBold,
                                                color = Color(0xFFB42318),
                                                modifier = Modifier.clickable {
                                                    LocalEngineBridge.dismissOutboxOp(context, item.op_id) { res ->
                                                        res.fold(
                                                            onSuccess = { ok ->
                                                                if (ok) {
                                                                    Toast.makeText(context, "已移除该离线操作", Toast.LENGTH_SHORT).show()
                                                                } else {
                                                                    Toast.makeText(context, "未找到待移除的记录", Toast.LENGTH_SHORT).show()
                                                                }
                                                                refreshOutbox()
                                                                refreshData()
                                                            },
                                                            onFailure = { err ->
                                                                Toast.makeText(context, "移除失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                            }
                                                        )
                                                    }
                                                }
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            Spacer(modifier = Modifier.height(10.dp))

            // --- Route B vs Shadow P7 Quick Entry Card ---
            Card(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable { showRouteBComparison = true },
                shape = RoundedCornerShape(12.dp),
                colors = CardDefaults.cardColors(containerColor = Color.White),
                border = BorderStroke(1.dp, IndigoLight)
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 14.dp, vertical = 10.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.weight(1f)) {
                        Box(
                            modifier = Modifier
                                .size(28.dp)
                                .clip(RoundedCornerShape(8.dp))
                                .background(IndigoLight),
                            contentAlignment = Alignment.Center
                        ) {
                            Icon(
                                imageVector = Icons.Default.ShowChart,
                                contentDescription = null,
                                tint = IndigoPrimary,
                                modifier = Modifier.size(16.dp)
                            )
                        }
                        Spacer(modifier = Modifier.width(10.dp))
                        Column {
                            Text(
                                text = "路线B (E30 CV-IV) vs 原生产P7",
                                fontSize = 12.sp,
                                fontWeight = FontWeight.Bold,
                                color = TextPrimary
                            )
                            Text(
                                text = "查看每日收益曲线图与持仓差异变化说明",
                                fontSize = 10.sp,
                                color = TextSecondary
                            )
                        }
                    }
                    Icon(
                        imageVector = Icons.Default.ChevronRight,
                        contentDescription = null,
                        tint = IndigoPrimary,
                        modifier = Modifier.size(18.dp)
                    )
                }
            }

            Spacer(modifier = Modifier.height(10.dp))

            // --- Search Bar ---
            OutlinedTextField(
                value = searchQuery,
                onValueChange = { searchQuery = it },
                modifier = Modifier.fillMaxWidth(),
                placeholder = { Text("本地搜索标的代码或名称...", fontSize = 14.sp, color = TextSecondary) },
                leadingIcon = { Icon(Icons.Default.Search, contentDescription = "搜索", tint = TextSecondary) },
                trailingIcon = {
                    if (searchQuery.isNotEmpty()) {
                        IconButton(onClick = { searchQuery = "" }) {
                            Icon(Icons.Default.Clear, contentDescription = "清空", tint = TextSecondary)
                        }
                    }
                },
                singleLine = true,
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Search),
                keyboardActions = KeyboardActions(onSearch = { onSearchSubmit() }),
                shape = RoundedCornerShape(12.dp),
                colors = OutlinedTextFieldDefaults.colors(
                    focusedContainerColor = Color(0xFFF1F5F9),
                    unfocusedContainerColor = Color(0xFFF1F5F9),
                    focusedBorderColor = IndigoPrimary,
                    unfocusedBorderColor = Color.Transparent,
                    focusedTextColor = TextPrimary,
                    unfocusedTextColor = TextPrimary
                )
            )

            Spacer(modifier = Modifier.height(14.dp))

            // --- Monitor Title / List Header ---
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = "标的监控",
                    fontSize = 15.sp,
                    fontWeight = FontWeight.Bold,
                    color = TextPrimary
                )
                snapshot?.let {
                    Text(
                        text = "更新时间 ${getDisplayUpdateTime(it.round_time, it.generated_at)}",
                        fontSize = 11.sp,
                        color = TextSecondary
                    )
                }
            }

            Spacer(modifier = Modifier.height(8.dp))

            BehavioralFactorTargetBar(
                rows = snapshot?.rows.orEmpty(),
                onSelect = {}
            )

            if (snapshot?.rows.orEmpty().any { it.behavioral_factor?.selected == true }) {
                Spacer(modifier = Modifier.height(8.dp))
            }

            // --- Monitored List ---
            val filteredRows = remember(snapshot, searchQuery, isCommitteeUpdated) {
                val rows = snapshot?.rows ?: emptyList()
                val list = if (searchQuery.isEmpty()) {
                    rows
                } else {
                    rows.filter {
                        it.symbol.contains(searchQuery, ignoreCase = true) ||
                            it.name.contains(searchQuery, ignoreCase = true)
                    }
                }
                if (isCommitteeUpdated) {
                    list.sortedWith(executionOrderComparator)
                } else {
                    list.sortedByDescending { it.units * it.price.current }
                }
            }

            if (snapshot == null && isLoading) {
                Box(modifier = Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
                    CircularProgressIndicator(color = Color(0xFF2F80ED))
                }
            } else {
                PullToRefreshBox(
                    isRefreshing = isLoading,
                    onRefresh = { refreshData() },
                    modifier = Modifier.weight(1f).fillMaxWidth()
                ) {
                    if (filteredRows.isEmpty()) {
                        Box(modifier = Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                Text("暂无本地监控标的", color = Color(0xFF667085), fontSize = 14.sp)
                                Spacer(modifier = Modifier.height(6.dp))
                                Text("请在上方搜索代码添加，或在设置中导入配置文件", color = Color(0xFF94A3B8), fontSize = 11.sp)
                            }
                        }
                    } else {
                        LazyColumn(
                            modifier = Modifier.fillMaxSize(),
                            verticalArrangement = Arrangement.spacedBy(10.dp)
                        ) {
                            items(filteredRows, key = { it.symbol }) { row ->
                                val dismissState = rememberSwipeToDismissBoxState(
                                    confirmValueChange = { dismissValue ->
                                        when (dismissValue) {
                                            SwipeToDismissBoxValue.StartToEnd -> {
                                                val st = SyncClient.getStatus(context)
                                                if (st.paired && !st.canPushWrites) {
                                                    Toast.makeText(context, "当前已配对桌面端（只读镜像），请在桌面端操作", Toast.LENGTH_SHORT).show()
                                                } else if (row.is_holding) {
                                                    activeTradeSymbol = row.symbol
                                                    activeTradeRow = row
                                                    activeTradeVerdict = "BUY"
                                                    activeTradeSuggestedAlloc = row.operation?.suggested_alloc_cny ?: 0.0
                                                } else {
                                                    LocalEngineBridge.deleteFromWatchlist(
                                                        context,
                                                        row.symbol,
                                                        opId = java.util.UUID.randomUUID().toString()
                                                    ) { res ->
                                                        res.fold(
                                                            onSuccess = { msg ->
                                                                Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                                                                refreshOutbox()
                                                                refreshData()
                                                            },
                                                            onFailure = { err ->
                                                                Toast.makeText(context, "删除失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                            }
                                                        )
                                                    }
                                                }
                                                false
                                            }
                                            SwipeToDismissBoxValue.EndToStart -> {
                                                val st = SyncClient.getStatus(context)
                                                if (st.paired && !st.canPushWrites) {
                                                    Toast.makeText(context, "当前已配对桌面端（只读镜像），请在桌面端操作", Toast.LENGTH_SHORT).show()
                                                } else if (row.is_holding) {
                                                    activeTradeSymbol = row.symbol
                                                    activeTradeRow = row
                                                    activeTradeVerdict = "SELL"
                                                    activeTradeSuggestedAlloc = 0.0
                                                } else {
                                                    LocalEngineBridge.deleteFromWatchlist(
                                                        context,
                                                        row.symbol,
                                                        opId = java.util.UUID.randomUUID().toString()
                                                    ) { res ->
                                                        res.fold(
                                                            onSuccess = { msg ->
                                                                Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                                                                refreshOutbox()
                                                                refreshData()
                                                            },
                                                            onFailure = { err ->
                                                                Toast.makeText(context, "删除失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                            }
                                                        )
                                                    }
                                                }
                                                false
                                            }
                                            SwipeToDismissBoxValue.Settled -> false
                                        }
                                    }
                                )

                                SwipeToDismissBox(
                                    state = dismissState,
                                    backgroundContent = {
                                        val direction = dismissState.dismissDirection
                                        val alignment = when (direction) {
                                            SwipeToDismissBoxValue.StartToEnd -> Alignment.CenterStart
                                            SwipeToDismissBoxValue.EndToStart -> Alignment.CenterEnd
                                            else -> Alignment.Center
                                        }
                                        val color = when (direction) {
                                            SwipeToDismissBoxValue.StartToEnd -> {
                                                if (row.is_holding) Color(0xFFE8F8EE) else Color(0xFFFEECEB)
                                            }
                                            SwipeToDismissBoxValue.EndToStart -> Color(0xFFFEECEB)
                                            else -> Color.Transparent
                                        }
                                        val labelText = when (direction) {
                                            SwipeToDismissBoxValue.StartToEnd -> if (row.is_holding) "买入" else "取消关注"
                                            SwipeToDismissBoxValue.EndToStart -> if (row.is_holding) "卖出" else "取消关注"
                                            else -> ""
                                        }
                                        val textColor = when (direction) {
                                            SwipeToDismissBoxValue.StartToEnd -> if (row.is_holding) Color(0xFF089761) else Color(0xFFD92D20)
                                            SwipeToDismissBoxValue.EndToStart -> Color(0xFFD92D20)
                                            else -> Color.Transparent
                                        }
                                        val icon = when (direction) {
                                            SwipeToDismissBoxValue.StartToEnd -> if (row.is_holding) Icons.Default.Add else Icons.Default.Delete
                                            SwipeToDismissBoxValue.EndToStart -> if (row.is_holding) Icons.Default.Remove else Icons.Default.Delete
                                            else -> null
                                        }

                                        Box(
                                            modifier = Modifier
                                                .fillMaxSize()
                                                .clip(RoundedCornerShape(10.dp))
                                                .background(color)
                                                .padding(horizontal = 20.dp),
                                            contentAlignment = alignment
                                        ) {
                                            if (icon != null) {
                                                Row(verticalAlignment = Alignment.CenterVertically) {
                                                    if (direction == SwipeToDismissBoxValue.StartToEnd) {
                                                        Icon(icon, contentDescription = labelText, tint = textColor)
                                                        Spacer(modifier = Modifier.width(8.dp))
                                                        Text(labelText, color = textColor, fontWeight = FontWeight.Bold, fontSize = 14.sp)
                                                    } else {
                                                        Text(labelText, color = textColor, fontWeight = FontWeight.Bold, fontSize = 14.sp)
                                                        Spacer(modifier = Modifier.width(8.dp))
                                                        Icon(icon, contentDescription = labelText, tint = textColor)
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    content = {
                                        StockCard(
                                            row = row,
                                            onClick = {},
                                            onLongClick = {
                                                val st = SyncClient.getStatus(context)
                                                if (st.paired && !st.canPushWrites) {
                                                    Toast.makeText(context, "当前已配对桌面端（只读镜像），请在桌面端删除自选", Toast.LENGTH_SHORT).show()
                                                } else if (row.is_holding || row.units > 0.0) {
                                                    Toast.makeText(context, "${row.name}有持仓，不能删除", Toast.LENGTH_SHORT).show()
                                                } else {
                                                    deleteConfirmSymbol = row.symbol
                                                    deleteConfirmName = row.name
                                                }
                                            }
                                        )
                                    }
                                )
                            }
                        }
                    }
                }
            }
        }

        // --- Bottom Stock Selection Recommendation Bar (12:00 / 15:00 local schedule + manual trigger) ---
        val stocksRecommendation = remember(selection) {
            selection?.stocks?.sortedByDescending { it.score ?: 0.0 }?.take(6) ?: emptyList()
        }
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .background(Color.White)
                .padding(vertical = 8.dp)
        ) {
            HorizontalDivider(color = SlateBorder, thickness = 1.dp)
            Spacer(modifier = Modifier.height(6.dp))
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 16.dp, vertical = 2.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = "选股推荐 (12:00 / 15:00 自动)",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Bold,
                    color = TextSecondary
                )
                Text(
                    text = if (isSelectionRunning) "选股计算中..." else "立即选股",
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Bold,
                    color = if (isSelectionRunning) TextSecondary else IndigoPrimary,
                    modifier = Modifier.clickable(enabled = !isSelectionRunning) { runSelectionNow() }
                )
            }
            if (stocksRecommendation.isNotEmpty()) {
                Spacer(modifier = Modifier.height(6.dp))
                LazyRow(
                    modifier = Modifier.fillMaxWidth(),
                    contentPadding = PaddingValues(horizontal = 16.dp, vertical = 4.dp),
                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    items(stocksRecommendation) { stock ->
                        val score = stock.score ?: 0.0
                        val dotColor = when {
                            score >= 80.0 -> AShareRiseRed
                            score >= 60.0 -> Color(0xFFD97706)
                            else -> TextSecondary
                        }
                        Card(
                            modifier = Modifier.clickable { selectedSelectionStock = stock },
                            shape = RoundedCornerShape(10.dp),
                            colors = CardDefaults.cardColors(containerColor = Color.White),
                            border = BorderStroke(1.dp, SlateBorder),
                            elevation = CardDefaults.cardElevation(defaultElevation = 1.dp)
                        ) {
                            Row(
                                modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Box(
                                    modifier = Modifier
                                        .size(6.dp)
                                        .clip(RoundedCornerShape(50))
                                        .background(dotColor)
                                )
                                Spacer(modifier = Modifier.width(6.dp))
                                Text(
                                    text = stock.name ?: stock.symbol,
                                    fontSize = 12.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextPrimary
                                )
                                Spacer(modifier = Modifier.width(6.dp))
                                Text(
                                    text = String.format("%.0f分", score),
                                    fontSize = 10.sp,
                                    color = TextSecondary,
                                    fontWeight = FontWeight.Medium
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    // --- Overlay Dialogs ---

    if (showReleaseT2Confirm) {
        AlertDialog(
            onDismissRequest = { showReleaseT2Confirm = false },
            title = { Text("释放T+2代收资金", fontWeight = FontWeight.Bold) },
            text = { Text("确定要将港股通 T+2 代收资金 ¥${String.format("%,.2f", snapshot?.t2_pending_cash_cny ?: 0.0)} 释放为可用资金吗？此操作将更新本地账本与持仓配置。") },
            confirmButton = {
                TextButton(
                    onClick = {
                        showReleaseT2Confirm = false
                        val currentSnap = snapshot
                        if (currentSnap != null && currentSnap.t2_pending_cash_cny > 0.0) {
                            LocalEngineBridge.releaseT2Cash(
                                context = context,
                                opId = java.util.UUID.randomUUID().toString()
                            ) { res ->
                                res.fold(
                                    onSuccess = { msg ->
                                        Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                                        refreshOutbox()
                                        refreshData()
                                    },
                                    onFailure = { err ->
                                        Toast.makeText(context, "释放失败: ${err.message}", Toast.LENGTH_LONG).show()
                                    }
                                )
                            }
                        }
                    }
                ) {
                    Text("确定", color = Color(0xFF10B981))
                }
            },
            dismissButton = {
                TextButton(onClick = { showReleaseT2Confirm = false }) {
                    Text("取消", color = Color.Gray)
                }
            }
        )
    }

    if (showRouteBComparison) {
        RouteBVsP7Dialog(
            onClose = { showRouteBComparison = false },
            onSnapshotUpdated = { snap ->
                snapshot = snap
                isCommitteeUpdated = true
            }
        )
    }

    if (showSettings) {
        SettingsDialog(
            onClose = { showSettings = false },
            onRefresh = {
                refreshOutbox()
                refreshData()
            },
            onSelectionTrigger = {
                val intent = Intent(context, AutoRefreshService::class.java).apply {
                    action = AutoRefreshService.ACTION_RUN_SELECTION_NOW
                }
                if (AutoRefreshService.isRunning) {
                    ContextCompat.startForegroundService(context, intent)
                } else {
                    runSelectionNow()
                }
            }
        )
    }

    if (showNews) {
        NewsDialog(
            news = news,
            snapshot = snapshot,
            onClose = { showNews = false },
            onViewDetails = { leader ->
                val symbol = leader.symbol ?: leader.code ?: ""
                val name = leader.name ?: ""
                val existing = snapshot?.rows?.find { it.symbol.uppercase() == symbol.uppercase() || it.name == name }
                if (existing != null) {
                    activeCommitteeSymbol = existing.symbol
                    activeCommitteeRow = existing
                } else {
                    val dummy = HoldingRow(
                        symbol = symbol,
                        name = name,
                        market = if (symbol.length == 5) "hk" else "a",
                        state = "watch",
                        price = HoldingRowPrice(0.0, 0.0, 0.0),
                        operation = Operation(verdict = "HOLD"),
                        _is_resolving = true
                    )
                    activeCommitteeSymbol = symbol
                    activeCommitteeRow = dummy
                }
                showNews = false
            }
        )
    }

    selectedSelectionStock?.let { stock ->
        SelectionStockDialog(
            stock = stock,
            onClose = { selectedSelectionStock = null },
            onWatchlistAdded = { msg ->
                Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                refreshData()
            }
        )
    }

    activeCommitteeSymbol?.let { symbol ->
        activeCommitteeRow?.let { row ->
            val initialWatchlist = remember(snapshot) {
                snapshot?.rows?.map { it.symbol.uppercase() }?.toSet() ?: emptySet()
            }
            val inWatchlist = symbol.uppercase() in initialWatchlist

            val holdingsList = snapshot?.rows?.filter { it.is_holding }?.map { r ->
                mapOf(
                    "symbol" to r.symbol,
                    "name" to r.name,
                    "weight_pct" to r.position_pct,
                    "cost" to r.cost,
                    "current_price" to r.price.current
                )
            } ?: emptyList()
            val holdingsJson = Gson().toJson(holdingsList)

            CommitteeAnalysisDialog(
                symbol = symbol,
                row = row,
                inWatchlist = inWatchlist,
                onClose = {
                    activeCommitteeSymbol = null
                    activeCommitteeRow = null
                },
                onWatchlistAdded = { msg ->
                    Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                    refreshData()
                },
                onTradeExecuted = { msg ->
                    Toast.makeText(context, msg, Toast.LENGTH_LONG).show()
                    refreshData()
                },
                totalAssets = snapshot?.total_assets_cny ?: 100000.0,
                cash = snapshot?.cash_cny ?: 0.0,
                t2PendingCash = snapshot?.t2_pending_cash_cny ?: 0.0,
                holdingsJson = holdingsJson
            )
        }
    }

    if (deleteConfirmSymbol != null) {
        AlertDialog(
            onDismissRequest = {
                deleteConfirmSymbol = null
                deleteConfirmName = null
            },
            title = {
                Text(text = "确认删除", fontWeight = FontWeight.Bold, fontSize = 16.sp)
            },
            text = {
                Text(text = "确定要删除自选标的 ${deleteConfirmName ?: ""} (${deleteConfirmSymbol ?: ""}) 吗？")
            },
            confirmButton = {
                TextButton(
                    onClick = {
                        val sym = deleteConfirmSymbol!!
                        deleteConfirmSymbol = null
                        deleteConfirmName = null
                        val st = SyncClient.getStatus(context)
                        if (st.paired && !st.canPushWrites) {
                            Toast.makeText(context, "当前已配对桌面端（只读镜像），请在桌面端删除自选", Toast.LENGTH_SHORT).show()
                            return@TextButton
                        }
                        LocalEngineBridge.deleteFromWatchlist(
                            context,
                            sym,
                            opId = java.util.UUID.randomUUID().toString()
                        ) { res ->
                            res.fold(
                                onSuccess = { msg ->
                                    Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                                    refreshOutbox()
                                    refreshData()
                                },
                                onFailure = { err ->
                                    Toast.makeText(context, "删除失败: ${err.message}", Toast.LENGTH_LONG).show()
                                }
                            )
                        }
                    }
                ) {
                    Text("确认", color = AShareRiseRed, fontWeight = FontWeight.Bold)
                }
            },
            dismissButton = {
                TextButton(
                    onClick = {
                        deleteConfirmSymbol = null
                        deleteConfirmName = null
                    }
                ) {
                    Text("取消", color = TextSecondary)
                }
            }
        )
    }

    if (activeTradeSymbol != null && activeTradeRow != null && activeTradeVerdict != null) {
        TradeExecutionDialog(
            row = activeTradeRow!!,
            verdict = activeTradeVerdict!!,
            suggestedAlloc = activeTradeSuggestedAlloc,
            onClose = {
                activeTradeSymbol = null
                activeTradeRow = null
                activeTradeVerdict = null
            },
            onDone = { msg ->
                activeTradeSymbol = null
                activeTradeRow = null
                activeTradeVerdict = null
                Toast.makeText(context, msg, Toast.LENGTH_LONG).show()
                refreshOutbox()
                refreshData()
            }
        )
    }
}
