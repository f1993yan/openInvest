package com.f1993yan.openInvest

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.ShowChart
import androidx.compose.material.icons.filled.Warning
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.f1993yan.openInvest.network.*
import com.f1993yan.openInvest.ui.theme.*
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

private val RouteBColor = Color(0xFFEF4444)
private val ShadowP7Color = Color(0xFF0EA5E9)

@Composable
fun RouteBVsP7Dialog(
    onClose: () -> Unit,
    onSnapshotUpdated: (SnapshotResponse) -> Unit = {}
) {
    val context = LocalContext.current
    val syncStatus = remember { SyncClient.getStatus(context) }
    var data by remember { mutableStateOf<RouteBVsP7ComparisonResponse?>(null) }
    var isLoading by remember { mutableStateOf(true) }
    var errorText by remember { mutableStateOf<String?>(null) }

    fun loadComparison() {
        isLoading = true
        errorText = null
        LocalEngineBridge.getRouteBVsP7Comparison(context) { res ->
            isLoading = false
            res.fold(
                onSuccess = { parsed -> data = parsed },
                onFailure = { err -> errorText = err.message ?: "读取失败" }
            )
        }
    }

    fun refreshFromDesktopOrLocal() {
        val st = SyncClient.getStatus(context)
        if (st.paired) {
            isLoading = true
            errorText = null
            SyncClient.syncNow(context, forceSnapshot = false) { res ->
                res.onSuccess { outcome ->
                    outcome.snapshot?.let(onSnapshotUpdated)
                }
                loadComparison()
            }
        } else {
            loadComparison()
        }
    }

    fun triggerFullAndReload() {
        isLoading = true
        errorText = null
        LocalEngineBridge.runFullAnalysis(context) { fullRes ->
            fullRes.onSuccess { res ->
                res.snapshot?.let(onSnapshotUpdated)
                loadComparison()
            }.onFailure {
                isLoading = false
                errorText = it.message ?: "全量分析失败"
            }
        }
    }

    LaunchedEffect(Unit) {
        loadComparison()
    }

    Dialog(
        onDismissRequest = onClose,
        properties = DialogProperties(usePlatformDefaultWidth = false)
    ) {
        Surface(
            modifier = Modifier
                .fillMaxWidth(0.95f)
                .fillMaxHeight(0.92f),
            shape = RoundedCornerShape(18.dp),
            color = SlateBackground
        ) {
            Column(modifier = Modifier.fillMaxSize()) {
                // Header
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(Color.White)
                        .padding(horizontal = 16.dp, vertical = 12.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Row(modifier = Modifier.weight(1f), verticalAlignment = Alignment.CenterVertically) {
                        Icon(
                            imageVector = Icons.Default.ShowChart,
                            contentDescription = null,
                            tint = IndigoPrimary,
                            modifier = Modifier.size(20.dp)
                        )
                        Spacer(modifier = Modifier.width(8.dp))
                        Column {
                            Text(
                                text = "路线B vs 原生产P7",
                                fontSize = 16.sp,
                                fontWeight = FontWeight.ExtraBold,
                                color = TextPrimary
                            )
                            Text(
                                text = if (syncStatus.paired || data?.authoritative_source == "desktop_mirror") {
                                    "桌面权威镜像 · 只读同步"
                                } else {
                                    "本机账本 · P7 模拟"
                                },
                                fontSize = 10.sp,
                                color = if (syncStatus.paired || data?.authoritative_source == "desktop_mirror") Color(0xFF067647) else TextSecondary
                            )
                        }
                    }

                    Row(verticalAlignment = Alignment.CenterVertically) {
                        data?.takeIf { it.initialized }?.let { d ->
                            Box(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(50))
                                    .background(IndigoLight)
                                    .padding(horizontal = 8.dp, vertical = 3.dp)
                            ) {
                                Text(
                                    text = "${d.completed_cycles}/${d.target_cycles}周",
                                    fontSize = 10.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = IndigoPrimary
                                )
                            }
                        }
                        IconButton(onClick = { refreshFromDesktopOrLocal() }, enabled = !isLoading) {
                            Icon(Icons.Default.Refresh, contentDescription = "刷新", tint = TextSecondary)
                        }
                        IconButton(onClick = onClose) {
                            Icon(Icons.Default.Close, contentDescription = "关闭", tint = TextSecondary)
                        }
                    }
                }

                HorizontalDivider(color = SlateBorder, thickness = 1.dp)

                if (isLoading && data == null) {
                    Box(modifier = Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                        CircularProgressIndicator(color = IndigoPrimary)
                    }
                } else if (errorText != null) {
                    Box(modifier = Modifier.fillMaxSize().padding(24.dp), contentAlignment = Alignment.Center) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            Text(errorText ?: "加载失败", color = AShareRiseRed, fontSize = 13.sp)
                            Spacer(modifier = Modifier.height(10.dp))
                            Button(onClick = { loadComparison() }) {
                                Text("重试")
                            }
                        }
                    }
                } else if (data?.initialized != true) {
                    Column(
                        modifier = Modifier.fillMaxWidth().padding(24.dp),
                        verticalArrangement = Arrangement.spacedBy(12.dp),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        Text("等待建立对照", fontSize = 16.sp, fontWeight = FontWeight.Bold, color = TextPrimary)
                        Text(data?.waiting_message.orEmpty(), fontSize = 13.sp, color = TextSecondary)
                        if (data?.can_start == true) {
                            Button(onClick = { triggerFullAndReload() }, enabled = !isLoading) {
                                Text(if (isLoading) "分析中…" else "运行全量分析")
                            }
                        }
                    }
                } else {
                    val comp = data ?: return@Column
                    LazyColumn(
                        modifier = Modifier
                            .fillMaxSize()
                            .padding(horizontal = 14.dp),
                        contentPadding = PaddingValues(vertical = 12.dp),
                        verticalArrangement = Arrangement.spacedBy(12.dp)
                    ) {
                        // 1. Dark KPI Summary Card
                        item {
                            SummaryKpiCard(comp = comp)
                        }

                        // 2. Daily Return Curve Chart
                        item {
                            DailyReturnCurveCard(
                                comp = comp,
                                onTriggerAnalysis = { triggerFullAndReload() }
                            )
                        }

                        // 3. Summary & Change Notes + CV Exposure
                        item {
                            ChangeSummaryNotesCard(comp = comp)
                        }

                        // 4. Target Pool Comparison (Route B strict top 4 vs P7 top 7)
                        if (!comp.route_b_targets.isNullOrEmpty() || !comp.p7_targets.isNullOrEmpty()) {
                            item {
                                TargetPoolsCard(comp = comp)
                            }
                        }

                        // 5. Holdings Diff Header
                        item {
                            Row(
                                modifier = Modifier.fillMaxWidth().padding(horizontal = 2.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Text(
                                    text = "持仓与本轮执行",
                                    modifier = Modifier.weight(1f),
                                    fontSize = 14.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextPrimary
                                )
                                val diffCnt = comp.holding_diffs?.count { it.status != "same" } ?: 0
                                Text(
                                    text = "共 ${comp.holding_diffs?.size ?: 0} 只 · $diffCnt 只分化",
                                    fontSize = 11.sp,
                                    color = TextSecondary
                                )
                            }
                        }

                        val diffs = comp.holding_diffs.orEmpty()
                        if (diffs.isEmpty()) {
                            item {
                                Card(
                                    modifier = Modifier.fillMaxWidth(),
                                    shape = RoundedCornerShape(12.dp),
                                    colors = CardDefaults.cardColors(containerColor = Color.White),
                                    border = BorderStroke(1.dp, SlateBorder)
                                ) {
                                    Text(
                                        text = "当前暂无持仓记录",
                                        fontSize = 12.sp,
                                        color = TextSecondary,
                                        modifier = Modifier.padding(14.dp)
                                    )
                                }
                            }
                        } else {
                            items(diffs, key = { it.symbol }) { item ->
                                HoldingDiffCard(item = item)
                            }
                        }

                        // 6. Recent Operation Diffs
                        val opDiffs = comp.operation_diffs.orEmpty()
                        if (opDiffs.isNotEmpty()) {
                            item {
                                Text(
                                    text = "调仓提醒差异（非成交记录）",
                                    fontSize = 14.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextPrimary,
                                    modifier = Modifier.padding(top = 4.dp, start = 2.dp)
                                )
                            }
                            items(opDiffs) { op ->
                                OperationDiffCard(op = op)
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun SummaryKpiCard(comp: RouteBVsP7ComparisonResponse) {
    val diffPositive = comp.return_diff_pp >= 0.0
    val diffColor = if (diffPositive) Color(0xFFFCA5A5) else Color(0xFF6EE7B7)

    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(16.dp),
        colors = CardDefaults.cardColors(containerColor = Color.Transparent)
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .background(Brush.verticalGradient(listOf(DarkGradientStart, DarkGradientEnd)))
                .padding(16.dp)
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = if (comp.initialized && comp.start_date.isNotBlank()) {
                        "区间 ${comp.start_date} ~ ${comp.end_date.ifBlank { comp.start_date }}"
                    } else {
                        "影子 P7 尚未建账（完成首次全量分析后自动同步起点）"
                    },
                    fontSize = 11.sp,
                    color = Color(0xFF94A3B8)
                )
                if (comp.initialized) {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(50))
                            .background(Color(0xFF334155))
                            .padding(horizontal = 8.dp, vertical = 2.dp)
                    ) {
                        Text(
                            text = "差值 ${if (diffPositive) "+" else ""}${String.format("%.2f", comp.return_diff_pp)} pp",
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Bold,
                            color = diffColor
                        )
                    }
                }
            }

            Spacer(modifier = Modifier.height(12.dp))

            Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Column(modifier = Modifier.weight(1f)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(modifier = Modifier.size(8.dp).clip(CircleShape).background(RouteBColor))
                        Spacer(modifier = Modifier.width(6.dp))
                        Text("路线B (实盘)", fontSize = 11.sp, color = Color(0xFFCBD5E1))
                    }
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "${if (comp.live_return_pct >= 0) "+" else ""}${String.format("%.2f", comp.live_return_pct)}%",
                        fontSize = 21.sp,
                        fontWeight = FontWeight.ExtraBold,
                        color = Color.White
                    )
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "权益 ¥${String.format("%,.0f", comp.live_equity_cny)}",
                        fontSize = 11.sp,
                        color = Color(0xFF94A3B8)
                    )
                    Text(
                        text = "最大回撤 ${String.format("%.2f", comp.live_max_dd_pct)}% · ${comp.live_trades}笔",
                        fontSize = 10.sp,
                        color = Color(0xFF94A3B8)
                    )
                }

                Box(
                    modifier = Modifier
                        .padding(horizontal = 10.dp, vertical = 4.dp)
                        .width(1.dp)
                        .height(68.dp)
                        .background(Color(0xFF334155))
                )

                Column(modifier = Modifier.weight(1f), horizontalAlignment = Alignment.End) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(modifier = Modifier.size(8.dp).clip(CircleShape).background(ShadowP7Color))
                        Spacer(modifier = Modifier.width(6.dp))
                        Text("原生产P7 (影子)", fontSize = 11.sp, color = Color(0xFFCBD5E1))
                    }
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "${if (comp.shadow_return_pct >= 0) "+" else ""}${String.format("%.2f", comp.shadow_return_pct)}%",
                        fontSize = 21.sp,
                        fontWeight = FontWeight.ExtraBold,
                        color = Color(0xFF38BDF8)
                    )
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "权益 ¥${String.format("%,.0f", comp.shadow_equity_cny)}",
                        fontSize = 11.sp,
                        color = Color(0xFF94A3B8)
                    )
                    Text(
                        text = "最大回撤 ${String.format("%.2f", comp.shadow_max_dd_pct)}% · ${comp.shadow_trades}笔",
                        fontSize = 10.sp,
                        color = Color(0xFF94A3B8)
                    )
                }
            }

            val reasons = comp.reasons.orEmpty()
            if (reasons.isNotEmpty()) {
                Spacer(modifier = Modifier.height(10.dp))
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(8.dp))
                        .background(Color(0x33EF4444))
                        .padding(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        imageVector = Icons.Default.Warning,
                        contentDescription = null,
                        tint = Color(0xFFFCA5A5),
                        modifier = Modifier.size(15.dp)
                    )
                    Spacer(modifier = Modifier.width(6.dp))
                    Text(
                        text = reasons.joinToString("；"),
                        fontSize = 10.sp,
                        color = Color(0xFFFEE2E2)
                    )
                }
            }
        }
    }
}

@Composable
private fun DailyReturnCurveCard(
    comp: RouteBVsP7ComparisonResponse,
    onTriggerAnalysis: () -> Unit
) {
    val curve = comp.daily_curve.orEmpty()
    var selectedIdx by remember(curve.size) {
        mutableIntStateOf((curve.size - 1).coerceAtLeast(0))
    }

    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(containerColor = Color.White),
        border = BorderStroke(1.dp, SlateBorder)
    ) {
        Column(modifier = Modifier.fillMaxWidth().padding(14.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text("每日收益曲线图", fontSize = 14.sp, fontWeight = FontWeight.Bold, color = TextPrimary)
                Row(verticalAlignment = Alignment.CenterVertically) {
                    LegendDot(color = RouteBColor, label = "路线B")
                    Spacer(modifier = Modifier.width(10.dp))
                    LegendDot(color = ShadowP7Color, label = "原生产P7")
                }
            }

            Spacer(modifier = Modifier.height(10.dp))

            if (!comp.initialized || curve.size < 2) {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(150.dp)
                        .clip(RoundedCornerShape(10.dp))
                        .background(SlateBackground),
                    contentAlignment = Alignment.Center
                ) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.padding(16.dp)) {
                        Text(
                            text = if (!comp.initialized) "暂未生成对照基线" else "已记录 ${curve.size} 个估值点，持续累积后绘制曲线",
                            fontSize = 12.sp,
                            color = TextSecondary
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        OutlinedButton(onClick = onTriggerAnalysis) {
                            Text("立即计算一轮并同步起点", fontSize = 11.sp)
                        }
                    }
                }
                return@Column
            }

            val rawMin = min(0.0, curve.minOf { min(it.live_return_pct, it.shadow_return_pct) })
            val rawMax = max(0.0, curve.maxOf { max(it.live_return_pct, it.shadow_return_pct) })
            val span = max(1.0, rawMax - rawMin)
            val yMin = rawMin - span * 0.14
            val yMax = rawMax + span * 0.14
            val yRange = max(1e-4, yMax - yMin)

            Row(modifier = Modifier.fillMaxWidth().height(190.dp)) {
                // Y-axis Labels
                Column(
                    modifier = Modifier
                        .width(44.dp)
                        .fillMaxHeight()
                        .padding(vertical = 4.dp),
                    verticalArrangement = Arrangement.SpaceBetween,
                    horizontalAlignment = Alignment.End
                ) {
                    Text(String.format("%+.1f%%", yMax), fontSize = 9.sp, color = TextSecondary)
                    Text("0.0%", fontSize = 9.sp, color = TextSecondary, fontWeight = FontWeight.Medium)
                    Text(String.format("%+.1f%%", yMin), fontSize = 9.sp, color = TextSecondary)
                }

                Spacer(modifier = Modifier.width(6.dp))

                // Chart Canvas
                Canvas(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxHeight()
                        .clip(RoundedCornerShape(8.dp))
                        .background(Color(0xFFFAFBFD))
                        .pointerInput(curve) {
                            detectTapGestures { offset ->
                                val padX = 12.dp.toPx()
                                val usableW = max(1f, size.width - padX * 2f)
                                val ratio = ((offset.x - padX) / usableW).coerceIn(0f, 1f)
                                val idx = (ratio * (curve.size - 1)).roundToInt().coerceIn(0, curve.size - 1)
                                selectedIdx = idx
                            }
                        }
                ) {
                    val padX = 12.dp.toPx()
                    val padY = 10.dp.toPx()
                    val w = max(1f, size.width - padX * 2f)
                    val h = max(1f, size.height - padY * 2f)

                    fun xFor(i: Int): Float =
                        if (curve.size <= 1) padX + w / 2f else padX + (i.toFloat() / (curve.size - 1)) * w

                    fun yFor(retPct: Double): Float {
                        val norm = ((retPct - yMin) / yRange).toFloat().coerceIn(0f, 1f)
                        return padY + h * (1f - norm)
                    }

                    // Horizontal 0% dashed line & boundary grid lines
                    val yZero = yFor(0.0)
                    drawLine(
                        color = Color(0xFFCBD5E1),
                        start = Offset(padX, yZero),
                        end = Offset(size.width - padX, yZero),
                        strokeWidth = 1.dp.toPx(),
                        pathEffect = PathEffect.dashPathEffect(floatArrayOf(8f, 6f), 0f)
                    )
                    listOf(0.25f, 0.5f, 0.75f).forEach { frac ->
                        val gy = padY + h * frac
                        drawLine(
                            color = Color(0xFFF1F5F9),
                            start = Offset(padX, gy),
                            end = Offset(size.width - padX, gy),
                            strokeWidth = 0.8.dp.toPx()
                        )
                    }

                    val livePath = Path()
                    val liveArea = Path()
                    val shadowPath = Path()

                    curve.forEachIndexed { idx, pt ->
                        val x = xFor(idx)
                        val yL = yFor(pt.live_return_pct)
                        val yS = yFor(pt.shadow_return_pct)
                        if (idx == 0) {
                            livePath.moveTo(x, yL)
                            liveArea.moveTo(x, yZero)
                            liveArea.lineTo(x, yL)
                            shadowPath.moveTo(x, yS)
                        } else {
                            livePath.lineTo(x, yL)
                            liveArea.lineTo(x, yL)
                            shadowPath.lineTo(x, yS)
                        }
                        if (idx == curve.size - 1) {
                            liveArea.lineTo(x, yZero)
                            liveArea.close()
                        }
                    }

                    drawPath(
                        path = liveArea,
                        brush = Brush.verticalGradient(
                            colors = listOf(RouteBColor.copy(alpha = 0.16f), Color.Transparent),
                            startY = padY,
                            endY = padY + h
                        )
                    )
                    drawPath(
                        path = shadowPath,
                        color = ShadowP7Color,
                        style = Stroke(width = 2.2.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)
                    )
                    drawPath(
                        path = livePath,
                        color = RouteBColor,
                        style = Stroke(width = 2.6.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)
                    )

                    // Point dots
                    curve.forEachIndexed { idx, pt ->
                        val x = xFor(idx)
                        val yL = yFor(pt.live_return_pct)
                        val yS = yFor(pt.shadow_return_pct)
                        drawCircle(color = ShadowP7Color, radius = 2.8.dp.toPx(), center = Offset(x, yS))
                        drawCircle(color = RouteBColor, radius = 3.2.dp.toPx(), center = Offset(x, yL))
                    }

                    // Active crosshair
                    val safeIdx = selectedIdx.coerceIn(0, curve.size - 1)
                    val selPt = curve[safeIdx]
                    val sx = xFor(safeIdx)
                    val syL = yFor(selPt.live_return_pct)
                    val syS = yFor(selPt.shadow_return_pct)
                    drawLine(
                        color = Color(0xFF94A3B8),
                        start = Offset(sx, padY),
                        end = Offset(sx, padY + h),
                        strokeWidth = 1.dp.toPx(),
                        pathEffect = PathEffect.dashPathEffect(floatArrayOf(5f, 5f), 0f)
                    )
                    drawCircle(color = Color.White, radius = 5.5.dp.toPx(), center = Offset(sx, syS))
                    drawCircle(color = ShadowP7Color, radius = 4.dp.toPx(), center = Offset(sx, syS))
                    drawCircle(color = Color.White, radius = 6.dp.toPx(), center = Offset(sx, syL))
                    drawCircle(color = RouteBColor, radius = 4.5.dp.toPx(), center = Offset(sx, syL))
                }
            }

            // X-axis first & last date captions
            Spacer(modifier = Modifier.height(4.dp))
            Row(
                modifier = Modifier.fillMaxWidth().padding(start = 50.dp),
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Text(curve.first().date, fontSize = 9.sp, color = TextSecondary)
                if (curve.size > 2) {
                    Text(curve[curve.size / 2].date, fontSize = 9.sp, color = TextSecondary)
                }
                Text(curve.last().date, fontSize = 9.sp, color = TextSecondary)
            }

            // Selected point inspector box
            val activePt = curve[selectedIdx.coerceIn(0, curve.size - 1)]
            Spacer(modifier = Modifier.height(10.dp))
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(10.dp))
                    .background(SlateBackground)
                    .padding(horizontal = 10.dp, vertical = 8.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column {
                    Text(
                        text = activePt.date + if (activePt.incomplete) " (盘中未完整)" else "",
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Bold,
                        color = TextPrimary
                    )
                    Text(
                        text = "超额 ${if (activePt.diff_pp >= 0) "+" else ""}${String.format("%.2f", activePt.diff_pp)} pp",
                        fontSize = 10.sp,
                        fontWeight = FontWeight.Bold,
                        color = if (activePt.diff_pp >= 0) AShareRiseRed else AShareFallGreen
                    )
                }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Column(horizontalAlignment = Alignment.End) {
                        Text(
                            text = "路线B ${if (activePt.live_return_pct >= 0) "+" else ""}${String.format("%.2f", activePt.live_return_pct)}%",
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Bold,
                            color = RouteBColor
                        )
                        Text(
                            text = "¥${String.format("%,.0f", activePt.live_equity)}",
                            fontSize = 9.sp,
                            color = TextSecondary
                        )
                    }
                    Column(horizontalAlignment = Alignment.End) {
                        Text(
                            text = "P7 ${if (activePt.shadow_return_pct >= 0) "+" else ""}${String.format("%.2f", activePt.shadow_return_pct)}%",
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Bold,
                            color = ShadowP7Color
                        )
                        Text(
                            text = "¥${String.format("%,.0f", activePt.shadow_equity)}",
                            fontSize = 9.sp,
                            color = TextSecondary
                        )
                    }
                }
            }

            // Quick date chips if multiple sessions
            if (curve.size > 2) {
                Spacer(modifier = Modifier.height(6.dp))
                LazyRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    itemsIndexed(curve) { idx, pt ->
                        val isSel = idx == selectedIdx
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(6.dp))
                                .background(if (isSel) IndigoLight else Color(0xFFF1F5F9))
                                .clickable { selectedIdx = idx }
                                .padding(horizontal = 8.dp, vertical = 4.dp)
                        ) {
                            Text(
                                text = pt.date.takeLast(5),
                                fontSize = 10.sp,
                                fontWeight = if (isSel) FontWeight.Bold else FontWeight.Normal,
                                color = if (isSel) IndigoPrimary else TextSecondary
                            )
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun LegendDot(color: Color, label: String) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Box(modifier = Modifier.size(8.dp).clip(CircleShape).background(color))
        Spacer(modifier = Modifier.width(4.dp))
        Text(label, fontSize = 11.sp, color = TextSecondary, fontWeight = FontWeight.Medium)
    }
}

@Composable
private fun ChangeSummaryNotesCard(comp: RouteBVsP7ComparisonResponse) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(containerColor = Color.White),
        border = BorderStroke(1.dp, SlateBorder)
    ) {
        Column(modifier = Modifier.fillMaxWidth().padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text("策略切换与变化摘要", fontSize = 14.sp, fontWeight = FontWeight.Bold, color = TextPrimary)
                comp.cv_exposure?.let { cv ->
                    if (cv.available) {
                        val bg = if (cv.triggered) LightRiseRed else Color(0xFFECFDF5)
                        val fg = if (cv.triggered) AShareRiseRed else Color(0xFF047857)
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(6.dp))
                                .background(bg)
                                .padding(horizontal = 7.dp, vertical = 2.dp)
                        ) {
                            Text(
                                text = if (cv.triggered) "CV限仓 ${cv.limit_pct}%" else "CV常态 ${cv.limit_pct}%",
                                fontSize = 10.sp,
                                fontWeight = FontWeight.Bold,
                                color = fg
                            )
                        }
                    }
                }
            }

            comp.summary_notes.orEmpty().forEach { note ->
                Row(modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.Top) {
                    Text("• ", fontSize = 12.sp, color = IndigoPrimary, fontWeight = FontWeight.Bold)
                    Text(note, fontSize = 12.sp, color = TextPrimary, lineHeight = 17.sp)
                }
            }
        }
    }
}

@Composable
private fun TargetPoolsCard(comp: RouteBVsP7ComparisonResponse) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(containerColor = Color.White),
        border = BorderStroke(1.dp, SlateBorder)
    ) {
        Column(modifier = Modifier.fillMaxWidth().padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("因子名单与参考权重", fontSize = 14.sp, fontWeight = FontWeight.Bold, color = TextPrimary)

            Text("路线B 严格前4 (E30)", fontSize = 11.sp, fontWeight = FontWeight.Bold, color = RouteBColor)
            LazyRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                items(comp.route_b_targets.orEmpty()) { t ->
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(6.dp))
                            .background(LightRiseRed)
                            .padding(horizontal = 8.dp, vertical = 4.dp)
                    ) {
                        Text(
                            text = "${t.name} ${String.format("%.1f%%", t.target_weight_pct)}",
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Bold,
                            color = AShareRiseRed
                        )
                    }
                }
            }

            Text("原生产 P7 · 前 4 新开 / 5–7 可保留", fontSize = 11.sp, fontWeight = FontWeight.Bold, color = ShadowP7Color)
            LazyRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                items(comp.p7_targets.orEmpty()) { t ->
                    val isRetention = t.retention_rank in 5..7
                    val bg = if (isRetention) Color(0xFFFEF3C7) else Color(0xFFE0F2FE)
                    val fg = if (isRetention) Color(0xFF92400E) else Color(0xFF0369A1)
                    val rankPrefix = if (t.retention_rank > 0) "#${t.retention_rank} " else ""
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(6.dp))
                            .background(bg)
                            .padding(horizontal = 8.dp, vertical = 4.dp)
                    ) {
                        Text(
                            text = "$rankPrefix${t.name}${if (isRetention) "(可保留)" else ""}",
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Bold,
                            color = fg
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun HoldingDiffCard(item: HoldingDiffItem) {
    val (badgeBg, badgeFg) = when (item.status) {
        "only_route_b" -> LightRiseRed to AShareRiseRed
        "only_p7" -> Color(0xFFE0F2FE) to Color(0xFF0369A1)
        "overweight_b" -> Color(0xFFFEF3C7) to Color(0xFF92400E)
        "overweight_p7" -> Color(0xFFEDE9FE) to Color(0xFF5B21B6)
        else -> Color(0xFFF1F5F9) to TextSecondary
    }

    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(12.dp),
        colors = CardDefaults.cardColors(containerColor = Color.White),
        border = BorderStroke(1.dp, if (item.status != "same") badgeFg.copy(alpha = 0.25f) else SlateBorder)
    ) {
        Column(modifier = Modifier.fillMaxWidth().padding(12.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column(Modifier.weight(1f)) {
                    Text(item.name, fontSize = 14.sp, fontWeight = FontWeight.Bold, color = TextPrimary)
                    Text(item.symbol, fontSize = 11.sp, color = TextSecondary)
                }
                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(6.dp))
                        .background(badgeBg)
                        .padding(horizontal = 8.dp, vertical = 3.dp)
                ) {
                    Text(
                        text = item.status_label,
                        fontSize = 10.sp,
                        fontWeight = FontWeight.Bold,
                        color = badgeFg
                    )
                }
            }

            Spacer(modifier = Modifier.height(8.dp))

            Column(
                modifier = Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp))
                    .background(SlateBackground).padding(10.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                HoldingMetric("", "路线 B · 本机", "P7 · 模拟", heading = true)
                HoldingMetric("当前持仓", "${item.live_units.roundToInt()} 股", "${item.shadow_units.roundToInt()} 股")
                HoldingMetric("持仓占比", String.format("%.1f%%", item.live_weight_pct), String.format("%.1f%%", item.shadow_weight_pct))
                if (item.live_progress != null || item.shadow_progress != null) {
                    HorizontalDivider(color = SlateBorder)
                    HoldingMetric("目标持仓", targetText(item.live_progress), targetText(item.shadow_progress))
                    HoldingMetric("已执行(净)", executedText(item.live_progress), executedText(item.shadow_progress))
                }
            }
            if (item.units_diff != 0.0) {
                val side = if (item.units_diff > 0) "多" else "少"
                Text(
                    "路线 B 比 P7 ${side}持有 ${abs(item.units_diff).roundToInt()} 股",
                    fontSize = 11.sp, color = TextSecondary, modifier = Modifier.padding(top = 8.dp)
                )
            }

            if (item.explanation.isNotBlank()) {
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = item.explanation,
                    fontSize = 11.sp,
                    color = TextSecondary,
                    lineHeight = 16.sp
                )
            }
        }
    }
}

private fun targetText(progress: AllocationProgress?): String =
    progress?.let { "${it.target_units.roundToInt()} 股" } ?: "暂无计划"

private fun executedText(progress: AllocationProgress?): String {
    val units = progress?.executed_units?.roundToInt() ?: return "暂无记录"
    return when {
        units > 0 -> "买入 $units 股"
        units < 0 -> "卖出 ${-units} 股"
        else -> "0 股"
    }
}

@Composable
private fun HoldingMetric(label: String, live: String, shadow: String, heading: Boolean = false) {
    val weight = if (heading) FontWeight.Bold else FontWeight.Medium
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(label, Modifier.weight(0.9f), fontSize = 11.sp, color = TextSecondary)
        Text(live, Modifier.weight(1.2f), fontSize = 12.sp, fontWeight = weight,
            color = if (heading) RouteBColor else TextPrimary)
        Text(shadow, Modifier.weight(1.2f), fontSize = 12.sp, fontWeight = weight,
            color = if (heading) ShadowP7Color else TextPrimary)
    }
}

@Composable
private fun OperationDiffCard(op: OperationDiffItem) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(10.dp),
        colors = CardDefaults.cardColors(containerColor = Color.White),
        border = BorderStroke(1.dp, SlateBorder)
    ) {
        Column(modifier = Modifier.fillMaxWidth().padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Text("${op.date} ${op.time}", fontSize = 11.sp, fontWeight = FontWeight.Bold, color = TextPrimary)
                Text(op.week, fontSize = 10.sp, color = TextSecondary)
            }
            Text("路线B: ${op.live_summary}", fontSize = 11.sp, color = RouteBColor)
            Text("原P7 : ${op.shadow_summary}", fontSize = 11.sp, color = ShadowP7Color)
            if (op.diff_note.isNotBlank()) {
                Text(op.diff_note, fontSize = 10.sp, color = TextSecondary)
            }
        }
    }
}
