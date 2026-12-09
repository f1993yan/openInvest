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
                            LocalEngineBridge.correctCash(context, cashVal, t2Val) { res ->
                                savingCash = false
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
                        enabled = !savingCash,
                        colors = ButtonDefaults.buttonColors(containerColor = IndigoPrimary),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Text(if (savingCash) "正在更新..." else "确认修正本地资金", color = Color.White, fontWeight = FontWeight.Bold)
                    }

                    Spacer(modifier = Modifier.height(14.dp))
                    HorizontalDivider(color = SlateBorder, thickness = 1.dp)
                    Spacer(modifier = Modifier.height(14.dp))

                    // --- 7. Local Cache Cleanup ---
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
                                    val modeObj = JSONObject().apply {
                                        put("mode", normalizedTradingMode)
                                        put("label", tradingModeLabel(normalizedTradingMode))
                                    }
                                    json.put("trading_mode", modeObj)
                                    saveLocalFile(context, "market_monitor_config.json", json.toString(2))
                                } catch (e: Exception) {
                                    Log.e("SettingsDialog", "Failed to update config file with trading mode", e)
                                }
                            }

                            LocalEngineBridge.ensureInitialized(context, force = true)
                            triggerRefreshService(context)
                            Toast.makeText(context, "本地设置已保存", Toast.LENGTH_SHORT).show()
                            onRefresh()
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
