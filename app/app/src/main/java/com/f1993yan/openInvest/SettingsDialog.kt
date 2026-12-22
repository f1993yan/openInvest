package com.f1993yan.openInvest

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.util.Log
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Info
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.core.content.ContextCompat
import com.f1993yan.openInvest.network.LocalEngineBridge
import com.f1993yan.openInvest.network.OutboxSummaryResponse
import com.f1993yan.openInvest.network.SyncClient
import com.f1993yan.openInvest.ui.theme.*
import org.json.JSONObject

private fun normalizeTradingMode(value: String?): String {
    val text = value?.trim()?.lowercase().orEmpty()
    return when (text) {
        "cash_recovery", "cash", "现金回收", "主动避险", "risk_off", "bear", "defensive" -> "cash_recovery"
        else -> "active_profit"
    }
}

private fun tradingModeLabel(value: String?): String {
    return when (normalizeTradingMode(value)) {
        "cash_recovery" -> "现金回收"
        else -> "主动盈利"
    }
}

@Composable
fun SettingsDialog(
    onClose: () -> Unit,
    onRefresh: () -> Unit = {},
    onSelectionTrigger: () -> Unit = {}
) {
    val context = LocalContext.current
    val prefs = remember { context.getSharedPreferences("open_invest_prefs", Context.MODE_PRIVATE) }

    var decisionMode by remember { mutableStateOf(prefs.getString("decision_mode", "algorithm_only") ?: "algorithm_only") }
    var apiKey by remember { mutableStateOf(prefs.getString("llm_api_key", "") ?: "") }
    var llmBaseUrl by remember { mutableStateOf(prefs.getString("llm_base_url", "") ?: "") }
    var model by remember { mutableStateOf(prefs.getString("llm_model", "gemini-2.5-pro") ?: "gemini-2.5-pro") }
    var tradingMode by remember { mutableStateOf(normalizeTradingMode(prefs.getString("trading_mode", "active_profit"))) }
    var serviceEnabled by remember { mutableStateOf(prefs.getBoolean("auto_refresh_enabled", true)) }
    var notificationsEnabled by remember { mutableStateOf(prefs.getBoolean("notifications_enabled", true)) }
    var dynamicIslandEnabled by remember { mutableStateOf(prefs.getBoolean("dynamic_island_enabled", true)) }
    var retentionLimit by remember { mutableStateOf(prefs.getInt("cache_retention_limit_months", 2).toString()) }

    var clearingCache by remember { mutableStateOf(false) }
    var savingCash by remember { mutableStateOf(false) }
    var runningSelection by remember { mutableStateOf(false) }
    var cashStr by remember { mutableStateOf("") }
    var t2CashStr by remember { mutableStateOf("") }
    var loadedCashVersion by remember { mutableStateOf<Int?>(null) }
    var loadedCashServerId by remember { mutableStateOf("") }
    var loadedCashEpoch by remember { mutableStateOf("") }
    var cashStateLoaded by remember { mutableStateOf(false) }

    var syncStatus by remember { mutableStateOf(SyncClient.getStatus(context)) }
    var realtimeConnected by remember { mutableStateOf(syncStatus.realtimeConnected) }
    DisposableEffect(Unit) {
        val listener: (Boolean) -> Unit = { connected ->
            realtimeConnected = connected
            syncStatus = SyncClient.getStatus(context)
        }
        SyncClient.addRealtimeStateListener(listener)
        onDispose {
            SyncClient.removeRealtimeStateListener(listener)
        }
    }
    var syncEnabled by remember { mutableStateOf(syncStatus.syncEnabled) }
    var syncPrimaryUrl by remember { mutableStateOf(syncStatus.primaryUrl) }
    var syncBackupUrl by remember { mutableStateOf(syncStatus.backupUrl) }
    var pairingCode by remember { mutableStateOf("") }
    var pairingInProgress by remember { mutableStateOf(false) }
    var syncingNow by remember { mutableStateOf(false) }
    var discoveringLan by remember { mutableStateOf(false) }
    var outboxSummary by remember { mutableStateOf<OutboxSummaryResponse?>(null) }
    var outboxLoaded by remember { mutableStateOf(false) }
    var showUnpairConfirmDialog by remember { mutableStateOf(false) }

    fun reloadSyncAndCash() {
        syncStatus = SyncClient.getStatus(context)
        LocalEngineBridge.getSyncState(context) { res ->
            res.fold(
                onSuccess = { st ->
                    if (st.paired || st.desktop_account_version > 0) {
                        cashStr = st.cash_cny.toString()
                        t2CashStr = st.t2_pending_cash_cny.toString()
                        loadedCashVersion = st.desktop_account_version.takeIf { it > 0 }
                        loadedCashServerId = st.desktop_server_id
                        loadedCashEpoch = st.desktop_ledger_epoch
                    }
                    cashStateLoaded = true
                },
                onFailure = {
                    cashStateLoaded = false
                }
            )
        }
        LocalEngineBridge.getPendingOutbox(context) { res ->
            res.fold(
                onSuccess = {
                    outboxSummary = it
                    outboxLoaded = true
                },
                onFailure = {
                    outboxLoaded = false
                }
            )
        }
    }

    LaunchedEffect(Unit) {
        val configStr = readLocalFile(context, "market_monitor_config.json")
        if (configStr != null) {
            try {
                val json = JSONObject(configStr)
                cashStr = json.optDouble("cash", 0.0).toString()
                t2CashStr = json.optDouble("t2_pending_cash", 0.0).toString()
                val tm = json.opt("trading_mode")
                if (tm is String) {
                    tradingMode = normalizeTradingMode(tm)
                } else if (tm is JSONObject) {
                    tradingMode = normalizeTradingMode(tm.optString("mode", "active_profit"))
                }
            } catch (e: Exception) {
                Log.e("SettingsDialog", "Failed to parse config values", e)
            }
        }
        reloadSyncAndCash()
    }

    val permissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { isGranted ->
        notificationsEnabled = isGranted
        if (!isGranted) {
            Toast.makeText(context, "未获得通知权限，已关闭通知", Toast.LENGTH_SHORT).show()
        }
    }

    val importConfigLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.OpenDocument()
    ) { uri: Uri? ->
        if (uri != null) {
            val content = readTextFromUri(context, uri)
            if (content.isNullOrBlank()) {
                Toast.makeText(context, "读取配置文件失败", Toast.LENGTH_SHORT).show()
            } else {
                LocalEngineBridge.importConfig(context, content) { res ->
                    res.fold(
                        onSuccess = { msg ->
                            Toast.makeText(context, msg, Toast.LENGTH_LONG).show()
                            onRefresh()
                        },
                        onFailure = { err ->
                            Toast.makeText(context, "导入失败: ${err.message}", Toast.LENGTH_LONG).show()
                        }
                    )
                }
            }
        }
    }

    val exportConfigLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.CreateDocument("application/json")
    ) { uri: Uri? ->
        if (uri != null) {
            LocalEngineBridge.exportConfig(context) { res ->
                res.fold(
                    onSuccess = { jsonText ->
                        try {
                            context.contentResolver.openOutputStream(uri)?.use { os ->
                                os.write(jsonText.toByteArray(Charsets.UTF_8))
                            }
                            Toast.makeText(context, "本地配置导出成功", Toast.LENGTH_SHORT).show()
                        } catch (e: Exception) {
                            Toast.makeText(context, "导出写入失败: ${e.message}", Toast.LENGTH_LONG).show()
                        }
                    },
                    onFailure = { err ->
                        Toast.makeText(context, "导出失败: ${err.message}", Toast.LENGTH_LONG).show()
                    }
                )
            }
        }
    }

    Dialog(onDismissRequest = onClose) {
        Card(
            modifier = Modifier
                .fillMaxWidth()
                .heightIn(max = 650.dp),
            shape = RoundedCornerShape(16.dp),
            colors = CardDefaults.cardColors(containerColor = Color.White),
            elevation = CardDefaults.cardElevation(defaultElevation = 8.dp)
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(20.dp)
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text("本地引擎与策略设置", fontSize = 18.sp, fontWeight = FontWeight.Bold, color = TextPrimary)

                    val serviceRunning = AutoRefreshService.isRunning
                    val serviceBg = if (serviceRunning) Color(0xFFECFDF5) else Color(0xFFF1F5F9)
                    val serviceTextCol = if (serviceRunning) Color(0xFF047857) else TextSecondary
                    val serviceText = if (serviceRunning) "后台服务: 运行中" else "后台服务: 已关闭"
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(50))
                            .background(serviceBg)
                            .padding(horizontal = 8.dp, vertical = 3.dp)
                    ) {
                        Text(serviceText, fontSize = 9.sp, fontWeight = FontWeight.Bold, color = serviceTextCol)
                    }
                }
                Spacer(modifier = Modifier.height(14.dp))

                Column(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxWidth()
                        .verticalScroll(rememberScrollState())
                ) {
                    // --- 1. Local Service & Schedule Info ---
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(10.dp))
                            .background(Color(0xFFF1F5F9))
                            .border(0.5.dp, SlateBorder, RoundedCornerShape(10.dp))
                            .padding(10.dp)
                    ) {
                        Column {
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Icon(
                                    imageVector = Icons.Default.Info,
                                    contentDescription = "本地模式",
                                    tint = IndigoPrimary,
                                    modifier = Modifier.size(14.dp)
                                )
                                Spacer(modifier = Modifier.width(4.dp))
                                Text(
                                    text = "纯本地独立运行（无需服务器）",
                                    fontSize = 11.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = TextPrimary
                                )
                            }
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = "• 行情价格：后台 Service 每 3 分钟自动本地刷新\n• 每日选股：每天 12:00 和 15:00 自动本地执行\n• 量化算法：与桌面端一致的行为因子、时空动量、交易成本优化与风控护栏",
                                fontSize = 10.sp,
                                color = TextSecondary,
                                lineHeight = 14.sp
                            )
                        }
                    }

                    Spacer(modifier = Modifier.height(12.dp))

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text("开启后台定时服务 (3分钟行情 + 12/15点选股)", fontSize = 13.sp, color = TextPrimary, modifier = Modifier.weight(1f))
                        Switch(
                            checked = serviceEnabled,
                            onCheckedChange = { serviceEnabled = it },
                            colors = SwitchDefaults.colors(checkedTrackColor = IndigoPrimary)
                        )
                    }

                    Spacer(modifier = Modifier.height(6.dp))
                    OutlinedButton(
                        onClick = {
                            runningSelection = true
                            onSelectionTrigger()
                            runningSelection = false
                            Toast.makeText(context, "已触发本地选股计算，完成后自动刷新推荐栏", Toast.LENGTH_SHORT).show()
                        },
                        enabled = !runningSelection,
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Text(if (runningSelection) "触发中..." else "立即本地执行一次选股", color = IndigoPrimary, fontWeight = FontWeight.Bold, fontSize = 12.sp)
                    }

                    Spacer(modifier = Modifier.height(12.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(12.dp))

                    // --- 2. Decision Mode ---
                    Text("决策计算模式", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(8.dp))
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(Color(0xFF1E293B), RoundedCornerShape(10.dp))
                            .padding(4.dp),
                        horizontalArrangement = Arrangement.spacedBy(4.dp)
                    ) {
                        listOf(
                            "algorithm_only" to "算法直出 (零LLM)",
                            "llm_committee" to "LLM 委员会辩论"
                        ).forEach { (mode, label) ->
                            val isSelected = decisionMode == mode
                            Box(
                                modifier = Modifier
                                    .weight(1f)
                                    .height(36.dp)
                                    .background(
                                        if (isSelected) IndigoPrimary else Color.Transparent,
                                        RoundedCornerShape(8.dp)
                                    )
                                    .clickable { decisionMode = mode },
                                contentAlignment = Alignment.Center
                            ) {
                                Text(
                                    text = label,
                                    color = if (isSelected) Color.White else TextSecondary,
                                    fontSize = 12.sp,
                                    fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal
                                )
                            }
                        }
                    }

                    if (decisionMode == "llm_committee") {
                        Spacer(modifier = Modifier.height(10.dp))
                        OutlinedTextField(
                            value = apiKey,
                            onValueChange = { apiKey = it },
                            modifier = Modifier.fillMaxWidth(),
                            label = { Text("LLM API Key") },
                            singleLine = true,
                            shape = RoundedCornerShape(10.dp),
                            visualTransformation = PasswordVisualTransformation(),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = IndigoPrimary,
                                focusedLabelColor = IndigoPrimary,
                                focusedTextColor = TextPrimary,
                                unfocusedTextColor = TextPrimary
                            )
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        OutlinedTextField(
                            value = llmBaseUrl,
                            onValueChange = { llmBaseUrl = it },
                            modifier = Modifier.fillMaxWidth(),
                            label = { Text("LLM API Base URL (可选)") },
                            singleLine = true,
                            shape = RoundedCornerShape(10.dp),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = IndigoPrimary,
                                focusedLabelColor = IndigoPrimary,
                                focusedTextColor = TextPrimary,
                                unfocusedTextColor = TextPrimary
                            )
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        OutlinedTextField(
                            value = model,
                            onValueChange = { model = it },
                            modifier = Modifier.fillMaxWidth(),
                            label = { Text("LLM Model Name") },
                            singleLine = true,
                            shape = RoundedCornerShape(10.dp),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = IndigoPrimary,
                                focusedLabelColor = IndigoPrimary,
                                focusedTextColor = TextPrimary,
                                unfocusedTextColor = TextPrimary
                            )
                        )
                    }

                    Spacer(modifier = Modifier.height(12.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(12.dp))

                    // --- 3. Trading Mode ---
                    Text("系统交易模式 (控制仓位与优化策略)", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(8.dp))
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(Color(0xFF1E293B), RoundedCornerShape(10.dp))
                            .padding(4.dp),
                        horizontalArrangement = Arrangement.spacedBy(4.dp)
                    ) {
                        listOf(
                            "active_profit" to "主动盈利",
                            "cash_recovery" to "现金回收"
                        ).forEach { (mode, label) ->
                            val isSelected = tradingMode == mode
                            val activeBgColor = when (mode) {
                                "active_profit" -> Color(0xFF6366F1)
                                "cash_recovery" -> Color(0xFFD97706)
                                else -> Color(0xFF6366F1)
                            }
                            Box(
                                modifier = Modifier
                                    .weight(1f)
                                    .height(36.dp)
                                    .background(
                                        if (isSelected) activeBgColor else Color.Transparent,
                                        RoundedCornerShape(8.dp)
                                    )
                                    .clickable { tradingMode = mode },
                                contentAlignment = Alignment.Center
                            ) {
                                Text(
                                    text = label,
                                    color = if (isSelected) Color.White else TextSecondary,
                                    fontSize = 12.sp,
                                    fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Normal
                                )
                            }
                        }
                    }

                    Spacer(modifier = Modifier.height(12.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(12.dp))

                    // --- 4. Notification & Overlay ---
                    Text("通知与悬浮窗设置", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(6.dp))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text("启用分析与信号系统通知", fontSize = 14.sp, color = TextPrimary)
                        Switch(
                            checked = notificationsEnabled,
                            colors = SwitchDefaults.colors(checkedTrackColor = IndigoPrimary),
                            onCheckedChange = { checked ->
                                if (checked) {
                                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                                        val hasPermission = ContextCompat.checkSelfPermission(
                                            context,
                                            Manifest.permission.POST_NOTIFICATIONS
                                        ) == PackageManager.PERMISSION_GRANTED
                                        if (hasPermission) {
                                            notificationsEnabled = true
                                        } else {
                                            permissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                                        }
                                    } else {
                                        notificationsEnabled = true
                                    }
                                } else {
                                    notificationsEnabled = false
                                }
                            }
                        )
                    }
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text("启用灵动岛悬浮通知", fontSize = 14.sp, color = TextPrimary)
                        Switch(
                            checked = dynamicIslandEnabled,
                            colors = SwitchDefaults.colors(checkedTrackColor = IndigoPrimary),
                            onCheckedChange = { checked ->
                                if (checked) {
                                    if (!Settings.canDrawOverlays(context)) {
                                        Toast.makeText(context, "请授予悬浮窗权限以启用灵动岛", Toast.LENGTH_LONG).show()
                                        val intent = Intent(
                                            Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                                            Uri.parse("package:${context.packageName}")
                                        )
                                        context.startActivity(intent)
                                        dynamicIslandEnabled = false
                                    } else {
                                        dynamicIslandEnabled = true
                                    }
                                } else {
                                    dynamicIslandEnabled = false
                                }
                            }
                        )
                    }

                    Spacer(modifier = Modifier.height(12.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(12.dp))

                    // --- 5. Local Config Import / Export ---
                    Text("本地配置文件管理 (JSON)", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(6.dp))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp)
                    ) {
                        Button(
                            onClick = { importConfigLauncher.launch(arrayOf("application/json", "text/*", "*/*")) },
                            enabled = !syncStatus.paired,
                            colors = ButtonDefaults.buttonColors(containerColor = Color(0xFF10B981)),
                            shape = RoundedCornerShape(10.dp),
                            modifier = Modifier
                                .weight(1f)
                                .height(40.dp)
                        ) {
                            Text("导入本地配置", color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.Bold)
                        }
                        Button(
                            onClick = { exportConfigLauncher.launch("market_monitor_config.json") },
                            colors = ButtonDefaults.buttonColors(containerColor = Color(0xFFF59E0B)),
                            shape = RoundedCornerShape(10.dp),
                            modifier = Modifier
                                .weight(1f)
                                .height(40.dp)
                        ) {
                            Text("导出本地配置", color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.Bold)
                        }
                    }

                    Spacer(modifier = Modifier.height(14.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(14.dp))

                    // --- 6. Local Cash Correction ---
                    Text("本地账户资金修正", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(6.dp))
                    OutlinedTextField(
                        value = cashStr,
                        onValueChange = { cashStr = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("可用现金 (CNY)") },
                        singleLine = true,
                        shape = RoundedCornerShape(10.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = IndigoPrimary,
                            focusedLabelColor = IndigoPrimary,
                            focusedTextColor = TextPrimary,
                            unfocusedTextColor = TextPrimary
                        )
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    OutlinedTextField(
                        value = t2CashStr,
                        onValueChange = { t2CashStr = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("T+2 待交收资金 (CNY)") },
                        singleLine = true,
                        shape = RoundedCornerShape(10.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = IndigoPrimary,
                            focusedLabelColor = IndigoPrimary,
                            focusedTextColor = TextPrimary,
                            unfocusedTextColor = TextPrimary
                        )
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Button(
                        onClick = {
                            val cashVal = cashStr.toDoubleOrNull()
                            val t2Val = t2CashStr.toDoubleOrNull()
                            if (cashVal == null || t2Val == null) {
                                Toast.makeText(context, "请输入有效的数字金额", Toast.LENGTH_SHORT).show()
                                return@Button
                            }
                            savingCash = true
                            LocalEngineBridge.correctCash(
                                context = context,
                                cash = cashVal,
                                t2PendingCash = t2Val,
                                opId = java.util.UUID.randomUUID().toString(),
                                baseAccountVersion = loadedCashVersion,
                                expectedServerId = loadedCashServerId,
                                expectedLedgerEpoch = loadedCashEpoch
                            ) { res ->
                                savingCash = false
                                reloadSyncAndCash()
                                res.fold(
                                    onSuccess = { msg ->
                                        Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
                                        onRefresh()
                                    },
                                    onFailure = { err ->
                                        Toast.makeText(context, "修正失败: ${err.message}", Toast.LENGTH_LONG).show()
                                    }
                                )
                            }
                        },
                        enabled = !savingCash && (
                            !syncStatus.paired || (
                                syncStatus.canPushWrites &&
                                    cashStateLoaded &&
                                    loadedCashVersion != null &&
                                    loadedCashServerId.isNotBlank() &&
                                    loadedCashEpoch.isNotBlank()
                            )
                        ),
                        colors = ButtonDefaults.buttonColors(containerColor = IndigoPrimary),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Text(
                            when {
                                syncStatus.paired && !syncStatus.canPushWrites -> "已配对只读镜像（请在桌面端修改资金）"
                                syncStatus.canPushWrites -> if (savingCash) "正在推送..." else "提交修正到桌面账本 (Outbox)"
                                savingCash -> "正在更新..."
                                else -> "确认修正本地资金"
                            },
                            color = Color.White,
                            fontWeight = FontWeight.Bold
                        )
                    }

                    Spacer(modifier = Modifier.height(14.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(14.dp))

                    // --- 7. Desktop Ledger Direct Sync (Phase 1A/1B Outbox) ---
                    Text("桌面端直连同步 (权威账本 · Outbox 双向)", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = IndigoPrimary)
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        if (syncStatus.paired) {
                            val roleLabel = if (syncStatus.canPushWrites) "双向同步 (mobile_sync)" else "只读镜像 (${syncStatus.deviceRole})"
                            val wsLabel = if (realtimeConnected) "实时推送已连接" else "轮询待机"
                            "已配对 [$roleLabel · $wsLabel] · seq=${syncStatus.lastSyncedSeq} · epoch=${syncStatus.ledgerEpoch.take(8)}" +
                                if (syncStatus.lastSyncAt.isNotBlank()) "\n上次同步: ${syncStatus.lastSyncAt}" else ""
                        } else {
                            "未配对桌面端。局域网优先，可选配置 Tailscale 备用地址，断网仍保持纯本地计算。"
                        },
                        fontSize = 11.sp,
                        color = if (syncStatus.paired) Color(0xFF067647) else TextSecondary
                    )
                    if (syncStatus.paired) {
                        Spacer(modifier = Modifier.height(6.dp))
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(8.dp))
                                .background(Color(0xFFF8FAFC))
                                .border(0.5.dp, SlateBorder, RoundedCornerShape(8.dp))
                                .padding(horizontal = 10.dp, vertical = 7.dp)
                        ) {
                            val pathLabel = syncStatus.activePathKind.ifBlank { "未连接" }
                            val epLabel = syncStatus.activeEndpoint.ifBlank { "-" }
                            val srvLabel = syncStatus.serverId.take(8).ifBlank { "-" }
                            val mirLabel = syncStatus.strategyMirrorHash.take(8).ifBlank { "-" }
                            Text(
                                text = "链路: $pathLabel · $epLabel\n设备: ${syncStatus.deviceId} · 桌面: $srvLabel · 策略哈希: $mirLabel",
                                fontSize = 10.sp,
                                lineHeight = 14.sp,
                                color = TextSecondary
                            )
                        }
                    }
                    if (syncStatus.lastError.isNotBlank()) {
                        Spacer(modifier = Modifier.height(2.dp))
                        Text("最近状态: ${syncStatus.lastError}", fontSize = 11.sp, color = Color(0xFFB42318))
                    }
                    Spacer(modifier = Modifier.height(6.dp))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text("启用桌面账本自动同步", fontSize = 12.sp, color = TextPrimary)
                        Row(
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            TextButton(
                                onClick = {
                                    discoveringLan = true
                                    SyncClient.discoverLanSyncServers(context) { found ->
                                        discoveringLan = false
                                        if (found.isNotEmpty()) {
                                            syncPrimaryUrl = found.first()
                                            Toast.makeText(context, "发现桌面端: ${found.first()}", Toast.LENGTH_SHORT).show()
                                        } else {
                                            Toast.makeText(context, "未扫描到局域网桌面同步服务", Toast.LENGTH_SHORT).show()
                                        }
                                    }
                                },
                                enabled = !discoveringLan,
                                contentPadding = PaddingValues(horizontal = 8.dp, vertical = 2.dp)
                            ) {
                                Text(
                                    if (discoveringLan) "扫描中..." else "扫描局域网",
                                    fontSize = 11.sp,
                                    color = IndigoPrimary
                                )
                            }
                            Switch(
                                checked = syncEnabled,
                                onCheckedChange = { checked ->
                                    syncEnabled = checked
                                    SyncClient.saveEndpoints(context, syncPrimaryUrl, syncBackupUrl, checked)
                                    if (checked) {
                                        SyncClient.startRealtimeStream(context)
                                    } else {
                                        SyncClient.stopRealtimeStream()
                                    }
                                    syncStatus = SyncClient.getStatus(context)
                                }
                            )
                        }
                    }
                    OutlinedTextField(
                        value = syncPrimaryUrl,
                        onValueChange = { syncPrimaryUrl = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("局域网主地址 (如 http://192.168.1.100:8766)") },
                        singleLine = true,
                        shape = RoundedCornerShape(10.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = IndigoPrimary,
                            focusedLabelColor = IndigoPrimary,
                            focusedTextColor = TextPrimary,
                            unfocusedTextColor = TextPrimary
                        )
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    OutlinedTextField(
                        value = syncBackupUrl,
                        onValueChange = { syncBackupUrl = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("Tailscale 备用地址 (可选，如 http://100.x.x.x:8766)") },
                        singleLine = true,
                        shape = RoundedCornerShape(10.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = IndigoPrimary,
                            focusedLabelColor = IndigoPrimary,
                            focusedTextColor = TextPrimary,
                            unfocusedTextColor = TextPrimary
                        )
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        OutlinedTextField(
                            value = pairingCode,
                            onValueChange = { pairingCode = it.take(12) },
                            modifier = Modifier.weight(1f),
                            label = { Text("6位配对码") },
                            singleLine = true,
                            shape = RoundedCornerShape(10.dp),
                            colors = OutlinedTextFieldDefaults.colors(
                                focusedBorderColor = IndigoPrimary,
                                focusedLabelColor = IndigoPrimary,
                                focusedTextColor = TextPrimary,
                                unfocusedTextColor = TextPrimary
                            )
                        )
                        Button(
                            onClick = {
                                pairingInProgress = true
                                SyncClient.pairWithDesktop(
                                    context = context,
                                    primaryUrl = syncPrimaryUrl,
                                    backupUrl = syncBackupUrl,
                                    pairingCode = pairingCode
                                ) { res ->
                                    pairingInProgress = false
                                    syncStatus = SyncClient.getStatus(context)
                                    res.fold(
                                        onSuccess = { outcome ->
                                            pairingCode = ""
                                            syncEnabled = true
                                            SyncClient.startRealtimeStream(context)
                                            reloadSyncAndCash()
                                            Toast.makeText(context, outcome.message, Toast.LENGTH_LONG).show()
                                            onRefresh()
                                        },
                                        onFailure = { err ->
                                            Toast.makeText(context, err.message ?: "配对失败", Toast.LENGTH_LONG).show()
                                        }
                                    )
                                }
                            },
                            enabled = !syncStatus.paired && !pairingInProgress && !syncingNow,
                            colors = ButtonDefaults.buttonColors(containerColor = Color(0xFF067647)),
                            shape = RoundedCornerShape(10.dp)
                        ) {
                            Text(if (pairingInProgress) "配对中..." else "配对并同步", color = Color.White, fontWeight = FontWeight.Bold)
                        }
                    }
                    if (syncStatus.paired) {
                        Spacer(modifier = Modifier.height(8.dp))
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            Button(
                                onClick = {
                                    SyncClient.saveEndpoints(context, syncPrimaryUrl, syncBackupUrl, syncEnabled)
                                    syncingNow = true
                                    SyncClient.syncNow(context, forceSnapshot = false) { res ->
                                        syncingNow = false
                                        reloadSyncAndCash()
                                        res.fold(
                                            onSuccess = { outcome ->
                                                Toast.makeText(context, outcome.message, Toast.LENGTH_SHORT).show()
                                                if (outcome.updated) {
                                                    onRefresh()
                                                }
                                            },
                                            onFailure = { err ->
                                                Toast.makeText(context, err.message ?: "同步失败", Toast.LENGTH_LONG).show()
                                            }
                                        )
                                    }
                                },
                                enabled = !syncingNow && !pairingInProgress,
                                colors = ButtonDefaults.buttonColors(containerColor = IndigoPrimary),
                                shape = RoundedCornerShape(10.dp),
                                modifier = Modifier.weight(1f)
                            ) {
                                Text(if (syncingNow) "同步中..." else "立即同步桌面账本", color = Color.White, fontWeight = FontWeight.Bold)
                            }
                            OutlinedButton(
                                onClick = {
                                    LocalEngineBridge.getPendingOutbox(context) { qRes ->
                                        qRes.fold(
                                            onSuccess = { liveBox ->
                                                outboxSummary = liveBox
                                                outboxLoaded = true
                                                val liveCount = liveBox.items.count {
                                                    it.status in setOf("PENDING", "SENDING", "CONFLICT", "INVALID")
                                                }
                                                if (liveCount > 0) {
                                                    showUnpairConfirmDialog = true
                                                } else {
                                                    SyncClient.unpair(context, purgeOutbox = true) { res ->
                                                        reloadSyncAndCash()
                                                        res.fold(
                                                            onSuccess = {
                                                                Toast.makeText(context, "已解除桌面端配对", Toast.LENGTH_SHORT).show()
                                                                onRefresh()
                                                            },
                                                            onFailure = { err ->
                                                                Toast.makeText(context, "解除配对失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                            }
                                                        )
                                                    }
                                                }
                                            },
                                            onFailure = {
                                                outboxLoaded = false
                                                showUnpairConfirmDialog = true
                                            }
                                        )
                                    }
                                },
                                shape = RoundedCornerShape(10.dp)
                            ) {
                                Text("解除配对", color = Color(0xFFB42318))
                            }
                        }

                        outboxSummary?.let { box ->
                            val unacked = box.items.filter { it.status in setOf("PENDING", "SENDING", "CONFLICT", "INVALID") }
                            if (unacked.isNotEmpty()) {
                                Spacer(modifier = Modifier.height(8.dp))
                                Box(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .clip(RoundedCornerShape(10.dp))
                                        .background(Color(0xFFF8FAFC))
                                        .border(1.dp, SlateBorder, RoundedCornerShape(10.dp))
                                        .padding(10.dp)
                                ) {
                                    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                        Text(
                                            text = "本地 Outbox 队列：待推送 ${box.pending_count} · 冲突 ${box.conflict_count} · 异常 ${box.invalid_count}",
                                            fontSize = 11.sp,
                                            fontWeight = FontWeight.Bold,
                                            color = TextPrimary
                                        )
                                        unacked.forEach { item ->
                                            Column(
                                                modifier = Modifier
                                                    .fillMaxWidth()
                                                    .clip(RoundedCornerShape(8.dp))
                                                    .background(Color.White)
                                                    .border(0.5.dp, SlateBorder, RoundedCornerShape(8.dp))
                                                    .padding(8.dp)
                                            ) {
                                                Text(
                                                    text = "${item.op_type} [${item.status}${if (item.error_code.isNotBlank()) ":${item.error_code}" else ""}] (v${item.base_account_version})",
                                                    fontSize = 11.sp,
                                                    fontWeight = FontWeight.SemiBold,
                                                    color = if (item.status == "PENDING" || item.status == "SENDING") IndigoPrimary else Color(0xFFB42318)
                                                )
                                                if (item.error_message.isNotBlank()) {
                                                    Text(item.error_message, fontSize = 10.sp, color = TextSecondary)
                                                }
                                                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                                                    if ((item.status == "CONFLICT" || item.status == "INVALID") && syncStatus.paired && syncStatus.canPushWrites) {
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
                                                                            reloadSyncAndCash()
                                                                            onRefresh()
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
                                                                        reloadSyncAndCash()
                                                                        onRefresh()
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

                    if (showUnpairConfirmDialog) {
                        val unconfirmedCount = outboxSummary?.items?.count {
                            it.status in setOf("PENDING", "SENDING", "CONFLICT", "INVALID")
                        } ?: 0
                        AlertDialog(
                            onDismissRequest = { showUnpairConfirmDialog = false },
                            title = { Text("确认解除配对", fontWeight = FontWeight.Bold, fontSize = 16.sp) },
                            text = {
                                Text(
                                    if (!outboxLoaded) {
                                        "无法读取本地 Outbox 队列状态，解除配对可能会清空未确认的离线操作。确定继续？"
                                    } else {
                                        "尚有 $unconfirmedCount 条未确认离线操作，解除配对将清空本地待推送队列，确定继续？"
                                    }
                                )
                            },
                            confirmButton = {
                                TextButton(
                                    onClick = {
                                        showUnpairConfirmDialog = false
                                        SyncClient.unpair(context, purgeOutbox = true) { res ->
                                            reloadSyncAndCash()
                                            res.fold(
                                                onSuccess = {
                                                    Toast.makeText(context, "已解除桌面端配对", Toast.LENGTH_SHORT).show()
                                                    onRefresh()
                                                },
                                                onFailure = { err ->
                                                    Toast.makeText(context, "解除配对失败: ${err.message}", Toast.LENGTH_LONG).show()
                                                }
                                            )
                                        }
                                    }
                                ) {
                                    Text("确认清空并解绑", color = Color(0xFFB42318), fontWeight = FontWeight.Bold)
                                }
                            },
                            dismissButton = {
                                TextButton(onClick = { showUnpairConfirmDialog = false }) {
                                    Text("取消")
                                }
                            }
                        )
                    }

                    Spacer(modifier = Modifier.height(14.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(14.dp))

                    // --- 8. Local Cache Cleanup ---
                    OutlinedTextField(
                        value = retentionLimit,
                        onValueChange = { retentionLimit = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("本地行情缓存保留上限 (月)") },
                        singleLine = true,
                        shape = RoundedCornerShape(10.dp),
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = IndigoPrimary,
                            focusedLabelColor = IndigoPrimary,
                            focusedTextColor = TextPrimary,
                            unfocusedTextColor = TextPrimary
                        )
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Button(
                        onClick = {
                            clearingCache = true
                            val limitMonths = retentionLimit.toIntOrNull() ?: 2
                            LocalEngineBridge.clearCache(context, limitMonths) { res ->
                                clearingCache = false
                                res.fold(
                                    onSuccess = { cfgResp ->
                                        Toast.makeText(context, cfgResp.message, Toast.LENGTH_SHORT).show()
                                    },
                                    onFailure = { err ->
                                        Toast.makeText(context, "清理缓存失败: ${err.message}", Toast.LENGTH_SHORT).show()
                                    }
                                )
                            }
                        },
                        enabled = !clearingCache,
                        colors = ButtonDefaults.buttonColors(containerColor = Color(0xFFEF4444)),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Text(if (clearingCache) "正在清理本地缓存..." else "清理本地过期缓存", color = Color.White, fontWeight = FontWeight.Bold)
                    }
                }

                Spacer(modifier = Modifier.height(16.dp))

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.End,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    TextButton(
                        onClick = onClose,
                        colors = ButtonDefaults.textButtonColors(contentColor = TextSecondary)
                    ) {
                        Text("取消", fontWeight = FontWeight.SemiBold)
                    }
                    Spacer(modifier = Modifier.width(12.dp))
                    Button(
                        colors = ButtonDefaults.buttonColors(containerColor = IndigoPrimary),
                        shape = RoundedCornerShape(10.dp),
                        onClick = {
                            val limitMonths = retentionLimit.toIntOrNull() ?: 2
                            val normalizedTradingMode = normalizeTradingMode(tradingMode)

                            prefs.edit()
                                .putString("decision_mode", decisionMode)
                                .putString("llm_api_key", apiKey)
                                .putString("llm_base_url", llmBaseUrl)
                                .putString("llm_model", model)
                                .putString("trading_mode", normalizedTradingMode)
                                .putBoolean("auto_refresh_enabled", serviceEnabled)
                                .putBoolean("notifications_enabled", notificationsEnabled)
                                .putBoolean("dynamic_island_enabled", dynamicIslandEnabled)
                                .putInt("cache_retention_limit_months", limitMonths)
                                .apply()

                            val configStr = readLocalFile(context, "market_monitor_config.json")
                            if (configStr != null) {
                                try {
                                    val json = JSONObject(configStr)
                                    json.put("trading_mode", normalizedTradingMode)
                                    saveLocalFile(context, "market_monitor_config.json", json.toString(2))
                                } catch (e: Exception) {
                                    Log.e("SettingsDialog", "Failed to update config file with trading mode", e)
                                }
                            }

                            SyncClient.saveEndpoints(context, syncPrimaryUrl, syncBackupUrl, syncEnabled)
                            LocalEngineBridge.reinitialize(context) {
                                triggerRefreshService(context)
                                onRefresh()
                            }
                            Toast.makeText(context, "本地设置已保存", Toast.LENGTH_SHORT).show()
                            onClose()
                        }
                    ) {
                        Text("保存设置", color = Color.White, fontWeight = FontWeight.Bold)
                    }
                }
            }
        }
    }
}
