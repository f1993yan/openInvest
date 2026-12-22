package com.f1993yan.openInvest.network

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import android.util.Log
import okhttp3.Dns
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.net.Inet4Address
import java.net.InetAddress
import java.net.Proxy
import java.net.URI
import java.security.KeyStore
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class SyncStatus(
    val paired: Boolean = false,
    val syncEnabled: Boolean = true,
    val primaryUrl: String = "",
    val backupUrl: String = "",
    val deviceId: String = "",
    val deviceName: String = "",
    val deviceRole: String = "mobile_readonly",
    val serverId: String = "",
    val ledgerEpoch: String = "",
    val lastSyncedSeq: Long = 0L,
    val lastSyncAt: String = "",
    val lastError: String = "",
    val activeEndpoint: String = "",
    val realtimeConnected: Boolean = false,
    val activePathKind: String = "",
    val strategyMirrorHash: String = "",
    val learnedEndpoints: List<String> = emptyList()
) {
    val canPushWrites: Boolean
        get() = paired && deviceRole in setOf("mobile_sync", "mobile_rw")
}

data class SyncOutcome(
    val updated: Boolean = false,
    val fullSnapshotInstalled: Boolean = false,
    val appliedEvents: Int = 0,
    val pushedAcked: Int = 0,
    val pushedConflicts: Int = 0,
    val snapshot: SnapshotResponse? = null,
    val status: SyncStatus = SyncStatus(),
    val message: String = ""
)

class SyncHttpException(val statusCode: Int, val bodyText: String, val endpoint: String) :
    RuntimeException("HTTP $statusCode from $endpoint: $bodyText")

/**
 * Pure JVM-testable endpoint validation and classification policies (no Android framework deps).
 */
object SyncEndpointPolicy {
    fun normalizeEndpoint(raw: String?): String {
        val cleaned = raw?.trim().orEmpty()
            .replace('：', ':')
            .replace('／', '/')
            .replace('．', '.')
            .trimEnd('/')
        if (cleaned.isEmpty()) return ""
        val withScheme = if (cleaned.startsWith("http://", ignoreCase = true) ||
            cleaned.startsWith("https://", ignoreCase = true)
        ) {
            cleaned
        } else {
            "http://$cleaned"
        }
        return try {
            val uri = URI(withScheme)
            if (uri.scheme.equals("http", ignoreCase = true) && uri.port == -1 && !uri.host.isNullOrBlank()) {
                "http://${uri.host}:8766"
            } else {
                withScheme
            }
        } catch (_: Exception) {
            withScheme
        }
    }

    fun isAutoDiscoveryAddress(addr: InetAddress): Boolean {
        if (addr !is Inet4Address) return false
        val b = addr.address
        val o1 = b[0].toInt() and 0xFF
        val o2 = b[1].toInt() and 0xFF
        // Strictly RFC1918 LAN + Tailscale CGNAT (100.64.0.0/10); reject loopback/link-local/docs/public
        if (o1 == 10) return true
        if (o1 == 172 && o2 in 16..31) return true
        if (o1 == 192 && o2 == 168) return true
        if (o1 == 100 && o2 in 64..127) return true
        return false
    }

    fun isSafeLearnedEndpoint(url: String): Boolean {
        return try {
            val uri = URI(url)
            val scheme = uri.scheme?.lowercase().orEmpty()
            if (scheme != "http" && scheme != "https") return false
            val host = uri.host?.lowercase()?.trim('[', ']').orEmpty()
            if (!host.matches(Regex("^\\d{1,3}(\\.\\d{1,3}){3}$"))) return false
            val addr = InetAddress.getByName(host)
            isAutoDiscoveryAddress(addr)
        } catch (_: Exception) {
            false
        }
    }

    fun isConfiguredEndpoint(url: String, primaryUrl: String, backupUrl: String): Boolean {
        val candidate = normalizeEndpoint(url)
        if (candidate.isEmpty()) return false
        val primary = normalizeEndpoint(primaryUrl)
        val backup = normalizeEndpoint(backupUrl)
        return (primary.isNotEmpty() && candidate == primary) ||
            (backup.isNotEmpty() && candidate == backup)
    }

    fun classifyEndpointPath(url: String?): String {
        val clean = normalizeEndpoint(url)
        if (clean.isEmpty()) return "未连接"
        return try {
            val uri = URI(clean)
            val scheme = uri.scheme?.lowercase().orEmpty()
            val host = uri.host?.lowercase()?.trim('[', ']').orEmpty()
            if (host == "127.0.0.1" || host == "::1" || host == "localhost") {
                return "USB 反向代理"
            }
            if (scheme == "https") {
                return "HTTPS"
            }
            val addr = if (host.matches(Regex("^\\d{1,3}(\\.\\d{1,3}){3}$"))) {
                InetAddress.getByName(host)
            } else {
                null
            }
            when {
                addr is Inet4Address && (addr.address[0].toInt() and 0xFF) == 100 &&
                    (addr.address[1].toInt() and 0xFF) in 64..127 -> "Tailscale"
                addr != null && addr.isLoopbackAddress -> "USB 反向代理"
                addr != null && (addr.isSiteLocalAddress || addr.isLinkLocalAddress) -> "局域网 LAN"
                else -> "局域网 LAN"
            }
        } catch (_: Exception) {
            "未知链路"
        }
    }
}

/**
 * Phase 1A read-only desktop ledger mirror client:
 * - LAN primary URL + optional Tailscale backup URL failover (6s timeout)
 * - Per-device Bearer token encrypted at rest using Android Keystore AES/GCM
 * - Incremental pull with automatic full snapshot recovery on epoch/cursor reset
 */
object SyncClient {
    private const val TAG = "SyncClient"
    private const val SYNC_PREFS = "open_invest_sync_prefs"
    private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
    private const val KEY_ALIAS = "open_invest_sync_device_token_key"
    private const val AES_TRANSFORMATION = "AES/GCM/NoPadding"

    private const val KEY_PRIMARY_URL = "primary_url"
    private const val KEY_BACKUP_URL = "backup_url"
    private const val KEY_SYNC_ENABLED = "sync_enabled"
    private const val KEY_DEVICE_ID = "device_id"
    private const val KEY_DEVICE_NAME = "device_name"
    private const val KEY_DEVICE_ROLE = "device_role"
    private const val KEY_SERVER_ID = "server_id"
    private const val KEY_LEDGER_EPOCH = "ledger_epoch"
    private const val KEY_LAST_SYNC_AT = "last_sync_at"
    private const val KEY_LAST_ERROR = "last_error"
    private const val KEY_ACTIVE_ENDPOINT = "active_endpoint"
    private const val KEY_LAST_SYNCED_SEQ = "last_synced_seq"
    private const val KEY_STRATEGY_MIRROR_HASH = "strategy_mirror_hash"
    private const val KEY_LEARNED_ENDPOINTS = "learned_endpoints"
    private const val KEY_TOKEN_CIPHER = "token_cipher"
    private const val KEY_TOKEN_IV = "token_iv"
    private const val MDNS_SERVICE_TYPE = "_openinvest-sync._tcp."

    private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()
    private val networkExecutor = Executors.newSingleThreadExecutor()
    private val wsScheduler = Executors.newSingleThreadScheduledExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val syncLock = Any()
    private val wsLock = Any()
    private val catchupInFlight = AtomicBoolean(false)
    private val catchupQueued = AtomicBoolean(false)
    private val wsGeneration = AtomicLong(0L)
    private val BACKOFF_SECONDS = longArrayOf(2L, 4L, 8L, 16L, 30L)
    private val realtimeListeners = mutableSetOf<(Boolean) -> Unit>()

    @Volatile
    private var wsConnected = false

    @Volatile
    private var streamDesired = false

    private var activeWebSocket: WebSocket? = null
    private var wsReconnectTask: ScheduledFuture<*>? = null
    private var wsBackoffIndex = 0
    private var wsEndpointIndex = 0
    private var wsAppContext: Context? = null
    private var wsSnapshotCallback: ((SnapshotResponse) -> Unit)? = null
    private var networkCallbackRegistered = false
    private var connectivityCallback: ConnectivityManager.NetworkCallback? = null
    private var lastNetworkEventAtMs = 0L

    fun addRealtimeStateListener(listener: (Boolean) -> Unit) {
        synchronized(realtimeListeners) {
            realtimeListeners.add(listener)
        }
        mainHandler.post { listener(wsConnected) }
    }

    fun removeRealtimeStateListener(listener: (Boolean) -> Unit) {
        synchronized(realtimeListeners) {
            realtimeListeners.remove(listener)
        }
    }

    private fun setWsConnected(connected: Boolean) {
        val changed = wsConnected != connected
        wsConnected = connected
        if (changed) {
            val snapshotListeners = synchronized(realtimeListeners) { realtimeListeners.toList() }
            mainHandler.post {
                snapshotListeners.forEach { it(connected) }
            }
        }
    }

    private val httpClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(6, TimeUnit.SECONDS)
            .readTimeout(6, TimeUnit.SECONDS)
            .writeTimeout(6, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .proxy(Proxy.NO_PROXY)
            .build()
    }

    private fun normalizeEndpoint(raw: String?): String = SyncEndpointPolicy.normalizeEndpoint(raw)

    private fun isPrivateOrTailscaleAddress(addr: InetAddress): Boolean {
        if (addr.isLoopbackAddress || addr.isSiteLocalAddress || addr.isLinkLocalAddress) return true
        if (addr is Inet4Address) {
            val b = addr.address
            val o1 = b[0].toInt() and 0xFF
            val o2 = b[1].toInt() and 0xFF
            // Tailscale CGNAT 100.64.0.0/10
            if (o1 == 100 && o2 in 64..127) return true
        }
        return false
    }

    /**
     * Resolves and validates destination addresses once per call so cleartext HTTP is bound
     * strictly to validated private LAN / Tailscale CGNAT / loopback IPs (no TOCTOU DNS rebinding)
     * with redirects and system/SOCKS proxies disabled.
     */
    private fun pinnedClientForEndpoint(url: String): OkHttpClient {
        val uri = URI(url)
        val scheme = uri.scheme?.lowercase().orEmpty()
        if (scheme == "https") return httpClient
        if (scheme != "http") {
            throw IllegalArgumentException("不支持的协议: $scheme")
        }
        val host = uri.host?.lowercase()?.trim('[', ']').orEmpty()
        if (host.isEmpty()) {
            throw IllegalArgumentException("无效同步地址: $url")
        }
        val resolved = InetAddress.getAllByName(host).toList()
        if (resolved.isEmpty() || !resolved.all { isPrivateOrTailscaleAddress(it) }) {
            throw IllegalArgumentException("非内网地址禁止使用明文 HTTP 传输令牌，请改用 HTTPS: $url")
        }
        val pinnedDns = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> = resolved
        }
        return httpClient.newBuilder()
            .dns(pinnedDns)
            .proxy(Proxy.NO_PROXY)
            .build()
    }

    fun classifyEndpointPath(url: String?): String = SyncEndpointPolicy.classifyEndpointPath(url)

    private fun isAutoDiscoveryAddress(addr: InetAddress): Boolean = SyncEndpointPolicy.isAutoDiscoveryAddress(addr)

    fun isSafeLearnedEndpoint(url: String): Boolean = SyncEndpointPolicy.isSafeLearnedEndpoint(url)

    fun isConfiguredEndpoint(url: String, primaryUrl: String, backupUrl: String): Boolean =
        SyncEndpointPolicy.isConfiguredEndpoint(url, primaryUrl, backupUrl)

    private fun isConfiguredEndpoint(appCtx: Context, url: String): Boolean {
        val prefs = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        return isConfiguredEndpoint(
            url = url,
            primaryUrl = prefs.getString(KEY_PRIMARY_URL, "").orEmpty(),
            backupUrl = prefs.getString(KEY_BACKUP_URL, "").orEmpty()
        )
    }

    private fun parseValidatedLearnedEndpoints(handshake: JSONObject): List<String> {
        val arr = handshake.optJSONArray("endpoints") ?: return emptyList()
        val out = LinkedHashSet<String>()
        for (i in 0 until arr.length()) {
            val item = arr.opt(i)
            val rawUrl = when (item) {
                is JSONObject -> item.optString("url", "")
                is String -> item
                else -> ""
            }
            val normalized = normalizeEndpoint(rawUrl)
            if (normalized.isNotEmpty() && isSafeLearnedEndpoint(normalized)) {
                out.add(normalized)
            }
        }
        return out.toList()
    }

    private fun loadLearnedEndpoints(prefs: android.content.SharedPreferences): List<String> {
        val raw = prefs.getString(KEY_LEARNED_ENDPOINTS, "").orEmpty()
        if (raw.isBlank()) return emptyList()
        return raw.lineSequence()
            .map { normalizeEndpoint(it) }
            .filter { it.isNotEmpty() && isSafeLearnedEndpoint(it) }
            .distinct()
            .toList()
    }

    private fun endpointsFor(context: Context): List<String> {
        val prefs = context.applicationContext.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        val active = normalizeEndpoint(prefs.getString(KEY_ACTIVE_ENDPOINT, ""))
        val primary = normalizeEndpoint(prefs.getString(KEY_PRIMARY_URL, ""))
        val backup = normalizeEndpoint(prefs.getString(KEY_BACKUP_URL, ""))
        val learned = loadLearnedEndpoints(prefs)
        val known = (listOf(primary, backup) + learned).filter { it.isNotEmpty() }.toSet()
        val ordered = LinkedHashSet<String>()
        if (active.isNotEmpty() && active in known) ordered.add(active)
        if (primary.isNotEmpty()) ordered.add(primary)
        if (backup.isNotEmpty()) ordered.add(backup)
        ordered.addAll(learned)
        return ordered.toList()
    }

    private fun getOrCreateAesKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing

        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    private fun encryptDeviceToken(token: String): Pair<String, String> {
        val cipher = Cipher.getInstance(AES_TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateAesKey())
        val ivB64 = Base64.encodeToString(cipher.iv, Base64.NO_WRAP)
        val cipherB64 = Base64.encodeToString(cipher.doFinal(token.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
        return ivB64 to cipherB64
    }

    private fun saveEncryptedDeviceToken(context: Context, ivB64: String, cipherB64: String) {
        val prefs = context.applicationContext.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        if (!prefs.edit().putString(KEY_TOKEN_IV, ivB64).putString(KEY_TOKEN_CIPHER, cipherB64).commit()) {
            throw IllegalStateException("保存设备凭证失败")
        }
    }

    private fun saveDeviceToken(context: Context, token: String) {
        val prefs = context.applicationContext.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        if (token.isBlank()) {
            if (!prefs.edit().remove(KEY_TOKEN_CIPHER).remove(KEY_TOKEN_IV).commit()) {
                throw IllegalStateException("清除本地设备凭证失败")
            }
            return
        }
        val (ivB64, cipherB64) = encryptDeviceToken(token)
        saveEncryptedDeviceToken(context, ivB64, cipherB64)
    }

    private fun loadDeviceToken(context: Context): String {
        val prefs = context.applicationContext.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        val ivB64 = prefs.getString(KEY_TOKEN_IV, "").orEmpty()
        val cipherB64 = prefs.getString(KEY_TOKEN_CIPHER, "").orEmpty()
        if (ivB64.isEmpty() || cipherB64.isEmpty()) return ""
        return try {
            val cipher = Cipher.getInstance(AES_TRANSFORMATION)
            val iv = Base64.decode(ivB64, Base64.NO_WRAP)
            val spec = GCMParameterSpec(128, iv)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateAesKey(), spec)
            String(cipher.doFinal(Base64.decode(cipherB64, Base64.NO_WRAP)), Charsets.UTF_8)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to decrypt sync device token", e)
            ""
        }
    }

    fun getStatus(context: Context): SyncStatus {
        val appCtx = context.applicationContext
        val prefs = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        val deviceId = prefs.getString(KEY_DEVICE_ID, "").orEmpty()
        val hasToken = loadDeviceToken(appCtx).isNotEmpty()
        val activeEp = prefs.getString(KEY_ACTIVE_ENDPOINT, "").orEmpty()
        return SyncStatus(
            paired = deviceId.isNotEmpty() && hasToken,
            syncEnabled = prefs.getBoolean(KEY_SYNC_ENABLED, true),
            primaryUrl = prefs.getString(KEY_PRIMARY_URL, "").orEmpty(),
            backupUrl = prefs.getString(KEY_BACKUP_URL, "").orEmpty(),
            deviceId = deviceId,
            deviceName = prefs.getString(KEY_DEVICE_NAME, defaultDeviceName()).orEmpty(),
            deviceRole = prefs.getString(KEY_DEVICE_ROLE, "mobile_readonly").orEmpty().ifBlank { "mobile_readonly" },
            serverId = prefs.getString(KEY_SERVER_ID, "").orEmpty(),
            ledgerEpoch = prefs.getString(KEY_LEDGER_EPOCH, "").orEmpty(),
            lastSyncedSeq = prefs.getLong(KEY_LAST_SYNCED_SEQ, 0L),
            lastSyncAt = prefs.getString(KEY_LAST_SYNC_AT, "").orEmpty(),
            lastError = prefs.getString(KEY_LAST_ERROR, "").orEmpty(),
            activeEndpoint = activeEp,
            realtimeConnected = wsConnected,
            activePathKind = classifyEndpointPath(activeEp),
            strategyMirrorHash = prefs.getString(KEY_STRATEGY_MIRROR_HASH, "").orEmpty(),
            learnedEndpoints = loadLearnedEndpoints(prefs)
        )
    }

    fun saveEndpoints(
        context: Context,
        primaryUrl: String,
        backupUrl: String,
        syncEnabled: Boolean
    ) {
        val prefs = context.applicationContext.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        prefs.edit()
            .putString(KEY_PRIMARY_URL, normalizeEndpoint(primaryUrl))
            .putString(KEY_BACKUP_URL, normalizeEndpoint(backupUrl))
            .putBoolean(KEY_SYNC_ENABLED, syncEnabled)
            .apply()
        if (!syncEnabled) {
            stopRealtimeStream()
        }
    }

    private fun registerNetworkCallback(appCtx: Context) {
        synchronized(wsLock) {
            if (networkCallbackRegistered) return
            val cm = appCtx.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    handleNetworkChanged(appCtx)
                }

                override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) {
                    if (networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
                        handleNetworkChanged(appCtx)
                    }
                }
            }
            try {
                val req = NetworkRequest.Builder()
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    .build()
                cm.registerNetworkCallback(req, cb)
                connectivityCallback = cb
                networkCallbackRegistered = true
            } catch (e: Exception) {
                Log.w(TAG, "registerNetworkCallback skipped: ${e.message}")
            }
        }
    }

    private fun unregisterNetworkCallback(appCtx: Context?) {
        val cb: ConnectivityManager.NetworkCallback?
        synchronized(wsLock) {
            if (!networkCallbackRegistered) return
            cb = connectivityCallback
            connectivityCallback = null
            networkCallbackRegistered = false
        }
        if (cb != null && appCtx != null) {
            try {
                val cm = appCtx.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
                cm?.unregisterNetworkCallback(cb)
            } catch (e: Exception) {
                Log.w(TAG, "unregisterNetworkCallback ignored: ${e.message}")
            }
        }
    }

    private fun handleNetworkChanged(appCtx: Context) {
        val nowMs = System.currentTimeMillis()
        val gen: Long
        synchronized(wsLock) {
            if (!streamDesired) return
            if (nowMs - lastNetworkEventAtMs < 2000L) return
            lastNetworkEventAtMs = nowMs
            wsBackoffIndex = 0
            wsReconnectTask?.cancel(false)
            wsReconnectTask = null
            gen = wsGeneration.incrementAndGet()
            val staleWs = activeWebSocket
            activeWebSocket = null
            setWsConnected(false)
            staleWs?.close(1000, "NETWORK_CHANGED")
        }
        wsScheduler.execute {
            connectWebSocketAsync(appCtx, gen)
        }
        triggerCatchupSync(appCtx)
    }

    /**
     * Best-effort mDNS LAN discovery for `_openinvest-sync._tcp.` using Android NsdManager.
     * Guarantees listener teardown after [timeoutMs] and filters strictly to private/Tailscale IPv4.
     */
    fun discoverLanSyncServers(
        context: Context,
        timeoutMs: Long = 3000L,
        onResult: (List<String>) -> Unit
    ) {
        val appCtx = context.applicationContext
        val nsd = appCtx.getSystemService(Context.NSD_SERVICE) as? NsdManager
        if (nsd == null) {
            mainHandler.post { onResult(emptyList()) }
            return
        }
        val discovered = LinkedHashSet<String>()
        val finished = AtomicBoolean(false)
        val lock = Any()
        var discoveryListener: NsdManager.DiscoveryListener? = null

        fun finishOnce() {
            if (!finished.compareAndSet(false, true)) return
            val listener = discoveryListener
            if (listener != null) {
                try {
                    nsd.stopServiceDiscovery(listener)
                } catch (_: Exception) {
                }
            }
            val list = synchronized(lock) { discovered.toList() }
            mainHandler.post { onResult(list) }
        }

        val listener = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}
            override fun onServiceFound(serviceInfo: NsdServiceInfo) {
                if (finished.get()) return
                try {
                    nsd.resolveService(serviceInfo, object : NsdManager.ResolveListener {
                        override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {}
                        override fun onServiceResolved(resolved: NsdServiceInfo) {
                            val hostAddr = resolved.host ?: return
                            val ip = hostAddr.hostAddress?.trim().orEmpty()
                            val port = resolved.port
                            if (ip.isEmpty() || port <= 0) return
                            if (!isAutoDiscoveryAddress(hostAddr)) return
                            val url = normalizeEndpoint("http://$ip:$port")
                            synchronized(lock) {
                                discovered.add(url)
                            }
                        }
                    })
                } catch (_: Exception) {
                }
            }

            override fun onServiceLost(serviceInfo: NsdServiceInfo) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                finishOnce()
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        }
        discoveryListener = listener
        try {
            nsd.discoverServices(MDNS_SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener)
            wsScheduler.schedule({ finishOnce() }, timeoutMs.coerceIn(500L, 10000L), TimeUnit.MILLISECONDS)
        } catch (e: Exception) {
            Log.w(TAG, "discoverLanSyncServers failed: ${e.message}")
            finishOnce()
        }
    }

    fun startRealtimeStream(context: Context, onSnapshotUpdated: ((SnapshotResponse) -> Unit)? = null) {
        val appCtx = context.applicationContext
        val status = getStatus(appCtx)
        if (!status.paired || !status.syncEnabled) {
            stopRealtimeStream()
            return
        }
        registerNetworkCallback(appCtx)
        val shouldLaunch: Boolean
        val gen: Long
        synchronized(wsLock) {
            wsAppContext = appCtx
            if (onSnapshotUpdated != null) {
                wsSnapshotCallback = onSnapshotUpdated
            }
            streamDesired = true
            if (activeWebSocket != null || wsReconnectTask?.isDone == false) {
                return
            }
            wsBackoffIndex = 0
            gen = wsGeneration.incrementAndGet()
            shouldLaunch = true
        }
        if (shouldLaunch) {
            // P1-01: Dispatch initial WS connection & DNS resolution off the main thread
            wsScheduler.execute {
                connectWebSocketAsync(appCtx, gen)
            }
        }
    }

    fun stopRealtimeStream() {
        val appCtx: Context?
        synchronized(wsLock) {
            appCtx = wsAppContext
            streamDesired = false
            wsGeneration.incrementAndGet()
            setWsConnected(false)
            wsReconnectTask?.cancel(false)
            wsReconnectTask = null
            val ws = activeWebSocket
            activeWebSocket = null
            ws?.close(1000, "CLIENT_STOP")
        }
        unregisterNetworkCallback(appCtx)
    }

    private fun httpToWsUrl(baseHttpUrl: String): String {
        val clean = baseHttpUrl.trimEnd('/')
        return when {
            clean.startsWith("https://", ignoreCase = true) ->
                "wss://" + clean.substring("https://".length) + "/api/sync/stream"
            clean.startsWith("http://", ignoreCase = true) ->
                "ws://" + clean.substring("http://".length) + "/api/sync/stream"
            else -> "ws://$clean/api/sync/stream"
        }
    }

    private fun scheduleWsReconnectLocked(appCtx: Context, rotateEndpoint: Boolean) {
        if (!streamDesired) return
        val status = getStatus(appCtx)
        if (!status.paired || !status.syncEnabled) {
            streamDesired = false
            return
        }
        wsReconnectTask?.cancel(false)
        if (rotateEndpoint) {
            wsEndpointIndex += 1
        }
        val nextGen = wsGeneration.incrementAndGet()
        val delaySec = BACKOFF_SECONDS[wsBackoffIndex.coerceIn(0, BACKOFF_SECONDS.lastIndex)]
        wsBackoffIndex = (wsBackoffIndex + 1).coerceAtMost(BACKOFF_SECONDS.lastIndex)
        wsReconnectTask = wsScheduler.schedule({
            synchronized(wsLock) {
                wsReconnectTask = null
                if (!streamDesired || activeWebSocket != null || wsGeneration.get() != nextGen) {
                    return@schedule
                }
            }
            connectWebSocketAsync(appCtx, nextGen)
        }, delaySec, TimeUnit.SECONDS)
    }

    private fun triggerCatchupSync(appCtx: Context) {
        if (!catchupInFlight.compareAndSet(false, true)) {
            catchupQueued.set(true)
            return
        }
        syncNow(appCtx, forceSnapshot = false) { res ->
            res.onSuccess { outcome ->
                val snap = outcome.snapshot
                val cb = synchronized(wsLock) { wsSnapshotCallback }
                if (outcome.updated && snap != null && cb != null) {
                    cb(snap)
                }
            }
            catchupInFlight.set(false)
            if (catchupQueued.compareAndSet(true, false) && streamDesired) {
                triggerCatchupSync(appCtx)
            }
        }
    }

    private fun handleWsAuthRevoked(
        appCtx: Context,
        reason: String,
        expectedGen: Long,
        expectedDeviceId: String,
        expectedServerId: String,
        sourceEndpoint: String
    ) {
        if (!isConfiguredEndpoint(appCtx, sourceEndpoint)) {
            Log.w(TAG, "Ignoring WS auth failure from unverified learned endpoint ($sourceEndpoint); rotating endpoint")
            synchronized(wsLock) {
                if (wsGeneration.get() != expectedGen) {
                    return
                }
                val ws = activeWebSocket
                activeWebSocket = null
                setWsConnected(false)
                ws?.close(1000, "FALLBACK_AUTH_REJECTED")
                scheduleWsReconnectLocked(appCtx, rotateEndpoint = true)
            }
            return
        }
        synchronized(wsLock) {
            if (wsGeneration.get() != expectedGen) {
                return
            }
            streamDesired = false
            wsGeneration.incrementAndGet()
            setWsConnected(false)
            wsReconnectTask?.cancel(false)
            wsReconnectTask = null
            val ws = activeWebSocket
            activeWebSocket = null
            ws?.close(1000, "AUTH_REVOKED")
        }
        unregisterNetworkCallback(appCtx)
        networkExecutor.execute {
            synchronized(syncLock) {
                // P1-02: Revalidate pairing identity before clearing persisted metadata
                val cur = getStatus(appCtx)
                if (!cur.paired || cur.deviceId != expectedDeviceId || (expectedServerId.isNotBlank() && cur.serverId != expectedServerId)) {
                    return@synchronized
                }
                runCatching { unpairLocked(appCtx, purgeOutbox = false) }
                appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                    .edit()
                    .putString(KEY_LAST_ERROR, reason)
                    .apply()
            }
        }
    }

    private fun isCurrentWsLocked(webSocket: WebSocket, expectedGen: Long): Boolean {
        return activeWebSocket === webSocket && wsGeneration.get() == expectedGen
    }

    private fun connectWebSocketAsync(appCtx: Context, expectedGen: Long) {
        val status = getStatus(appCtx)
        val endpoints = endpointsFor(appCtx)
        val token = loadDeviceToken(appCtx)
        if (!status.paired || !status.syncEnabled || endpoints.isEmpty() || token.isBlank()) {
            synchronized(wsLock) {
                if (wsGeneration.get() == expectedGen) {
                    streamDesired = false
                }
            }
            return
        }
        val activeEp = synchronized(wsLock) {
            if (!streamDesired || wsGeneration.get() != expectedGen || activeWebSocket != null) {
                return
            }
            endpoints[Math.floorMod(wsEndpointIndex, endpoints.size)]
        }
        val wsUrl = httpToWsUrl(activeEp)
        // P1-01: Perform DNS resolution and OkHttpClient pinning OUTSIDE wsLock on wsScheduler thread
        val client = try {
            pinnedClientForEndpoint(activeEp).newBuilder()
                .readTimeout(0, TimeUnit.MILLISECONDS)
                .pingInterval(20, TimeUnit.SECONDS)
                .build()
        } catch (e: Exception) {
            Log.w(TAG, "WS endpoint rejected ($activeEp): ${e.message}")
            synchronized(wsLock) {
                if (streamDesired && wsGeneration.get() == expectedGen && activeWebSocket == null) {
                    scheduleWsReconnectLocked(appCtx, rotateEndpoint = true)
                }
            }
            return
        }
        val expectedDeviceId = status.deviceId
        val expectedServerId = status.serverId
        val req = Request.Builder()
            .url(wsUrl)
            .addHeader("Authorization", "Bearer $token")
            .build()

        synchronized(wsLock) {
            if (!streamDesired || wsGeneration.get() != expectedGen || activeWebSocket != null) {
                return
            }
            val wsRef = client.newWebSocket(req, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    val accepted = synchronized(wsLock) {
                        if (!isCurrentWsLocked(webSocket, expectedGen)) {
                            false
                        } else {
                            setWsConnected(true)
                            wsBackoffIndex = 0
                            true
                        }
                    }
                    if (!accepted) {
                        webSocket.close(1000, "STALE_SOCKET")
                        return
                    }
                    Log.i(TAG, "WebSocket connected: $wsUrl")
                    triggerCatchupSync(appCtx)
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    // P1-02: Ignore delayed frames from obsolete sockets
                    val isCurrent = synchronized(wsLock) { isCurrentWsLocked(webSocket, expectedGen) }
                    if (!isCurrent) return
                    try {
                        val msg = JSONObject(text)
                        when (msg.optString("type")) {
                            "connected", "sync_hint" -> {
                                val local = getStatus(appCtx)
                                if (local.deviceId != expectedDeviceId) return
                                val remSeq = msg.optLong("latest_seq", local.lastSyncedSeq)
                                val remEpoch = msg.optString("ledger_epoch", local.ledgerEpoch)
                                val remSrv = msg.optString("server_id", local.serverId)
                                if (remSrv.isNotBlank() && local.serverId.isNotBlank() && remSrv != local.serverId) {
                                    Log.w(TAG, "Ignoring WS frame from mismatched server_id=$remSrv (expected=${local.serverId})")
                                    return
                                }
                                val remStratHash = msg.optString("strategy_mirror_hash", "")
                                val localStratHash = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                                    .getString(KEY_STRATEGY_MIRROR_HASH, "").orEmpty()
                                if (remSeq > local.lastSyncedSeq ||
                                    remEpoch != local.ledgerEpoch ||
                                    (remStratHash.isNotBlank() && remStratHash != localStratHash)
                                ) {
                                    triggerCatchupSync(appCtx)
                                }
                            }
                            "role_changed" -> {
                                triggerCatchupSync(appCtx)
                            }
                            "auth_revoked" -> {
                                handleWsAuthRevoked(
                                    appCtx,
                                    "桌面端已撤销当前设备授权，本地未确认队列已保留",
                                    expectedGen,
                                    expectedDeviceId,
                                    expectedServerId,
                                    activeEp
                                )
                            }
                        }
                    } catch (e: Exception) {
                        Log.w(TAG, "Failed to parse WS frame: ${e.message}")
                    }
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(1000, null)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    val isCurrent = synchronized(wsLock) {
                        if (isCurrentWsLocked(webSocket, expectedGen)) {
                            activeWebSocket = null
                            setWsConnected(false)
                            true
                        } else {
                            false
                        }
                    }
                    if (!isCurrent) return
                    if (code == 4401 || code == 4403) {
                        handleWsAuthRevoked(
                            appCtx,
                            "桌面端同步鉴权已失效 ($code)，本地未确认队列已保留",
                            expectedGen,
                            expectedDeviceId,
                            expectedServerId,
                            activeEp
                        )
                        return
                    }
                    synchronized(wsLock) {
                        if (wsGeneration.get() == expectedGen) {
                            scheduleWsReconnectLocked(appCtx, rotateEndpoint = false)
                        }
                    }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    val code = response?.code ?: 0
                    val isCurrent = synchronized(wsLock) {
                        if (isCurrentWsLocked(webSocket, expectedGen)) {
                            activeWebSocket = null
                            setWsConnected(false)
                            true
                        } else {
                            false
                        }
                    }
                    if (!isCurrent) return
                    if (code == 401 || code == 403) {
                        handleWsAuthRevoked(
                            appCtx,
                            "桌面端同步鉴权失败 (HTTP $code)，本地未确认队列已保留",
                            expectedGen,
                            expectedDeviceId,
                            expectedServerId,
                            activeEp
                        )
                        return
                    }
                    Log.w(TAG, "WebSocket failure ($wsUrl): ${t.message}")
                    synchronized(wsLock) {
                        if (wsGeneration.get() == expectedGen) {
                            scheduleWsReconnectLocked(appCtx, rotateEndpoint = true)
                        }
                    }
                }
            })
            activeWebSocket = wsRef
        }
    }

    fun unpair(context: Context, purgeOutbox: Boolean = true, onResult: ((Result<Unit>) -> Unit)? = null) {
        stopRealtimeStream()
        val appCtx = context.applicationContext
        networkExecutor.execute {
            synchronized(syncLock) {
                try {
                    // P1-02: Only explicit user unpair performs best-effort remote self-revoke
                    tryBestEffortSelfRevoke(appCtx)
                    unpairLocked(appCtx, purgeOutbox = purgeOutbox)
                    onResult?.let { postMain(it, Result.success(Unit)) }
                } catch (e: Exception) {
                    val msg = friendlyError(e)
                    appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                        .edit()
                        .putString(KEY_LAST_ERROR, msg)
                        .apply()
                    Log.e(TAG, "unpair failed: $msg", e)
                    onResult?.let { postMain(it, Result.failure(IllegalStateException(msg, e))) }
                }
            }
        }
    }

    private fun clearPrefsPairingLocked(appCtx: Context) {
        saveDeviceToken(appCtx, "")
        val cleared = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
            .edit()
            .remove(KEY_DEVICE_ID)
            .remove(KEY_DEVICE_ROLE)
            .remove(KEY_SERVER_ID)
            .remove(KEY_LEDGER_EPOCH)
            .remove(KEY_LAST_SYNC_AT)
            .remove(KEY_LAST_ERROR)
            .remove(KEY_ACTIVE_ENDPOINT)
            .remove(KEY_LAST_SYNCED_SEQ)
            .remove(KEY_STRATEGY_MIRROR_HASH)
            .remove(KEY_LEARNED_ENDPOINTS)
            .commit()
        if (!cleared) {
            throw IllegalStateException("清除本地配对配置失败")
        }
    }

    private fun tryBestEffortSelfRevoke(appCtx: Context) {
        val token = loadDeviceToken(appCtx)
        val eps = endpointsFor(appCtx)
        if (token.isBlank() || eps.isEmpty()) return
        try {
            executeJsonRequest(
                endpoints = eps,
                pathAndQuery = "/api/sync/devices/self/revoke",
                method = "POST",
                jsonBody = JSONObject(),
                bearerToken = token
            )
        } catch (e: Exception) {
            Log.w(TAG, "Best-effort self-revoke skipped: ${e.message}")
        }
    }

    private fun unpairLocked(appCtx: Context, purgeOutbox: Boolean = false) {
        val cleared = awaitBridge<Boolean> { cb ->
            LocalEngineBridge.clearSyncMetadata(appCtx, purgeOutbox = purgeOutbox, cb)
        }
        if (!cleared) {
            throw IllegalStateException("清除本地只读镜像状态失败")
        }
        clearPrefsPairingLocked(appCtx)
    }

    /**
     * Reconciles Android SharedPreferences pairing state with SQLite `sync_metadata`
     * so interrupted timeouts/crashes cannot leave read-only mirror and credentials out of sync.
     */
    fun reconcilePairingState(context: Context, onResult: ((Result<Boolean>) -> Unit)? = null) {
        val appCtx = context.applicationContext
        networkExecutor.execute {
            synchronized(syncLock) {
                try {
                    val result = reconcilePairingStateLocked(appCtx)
                    onResult?.let { postMain(it, Result.success(result)) }
                } catch (e: Exception) {
                    Log.w(TAG, "reconcilePairingState failed: ${e.message}", e)
                    onResult?.let { postMain(it, Result.failure(e)) }
                }
            }
        }
    }

    private fun reconcilePairingStateLocked(appCtx: Context): Boolean {
        val prefsPaired = getStatus(appCtx).paired
        val sqlState = awaitBridge<LocalSyncStateResponse> { cb ->
            LocalEngineBridge.getSyncState(appCtx, cb)
        }
        if (prefsPaired && !sqlState.paired) {
            clearPrefsPairingLocked(appCtx)
            return false
        }
        if (!prefsPaired && sqlState.paired) {
            // Never purge unconfirmed broker fills during automatic startup reconciliation
            val cleared = awaitBridge<Boolean> { cb ->
                LocalEngineBridge.clearSyncMetadata(appCtx, purgeOutbox = false, cb)
            }
            if (!cleared) {
                throw IllegalStateException("清理残留只读镜像状态失败")
            }
            return false
        }
        return prefsPaired && sqlState.paired
    }

    private fun defaultDeviceName(): String {
        val brand = Build.MANUFACTURER?.trim().orEmpty()
        val model = Build.MODEL?.trim().orEmpty()
        val combined = listOf(brand, model).filter { it.isNotEmpty() }.joinToString(" ")
        return if (combined.isNotEmpty()) combined else "Android Device"
    }

    private fun <T> postMain(callback: (Result<T>) -> Unit, result: Result<T>) {
        mainHandler.post { callback(result) }
    }

    private fun executeJsonRequest(
        endpoints: List<String>,
        pathAndQuery: String,
        method: String = "GET",
        bearerToken: String? = null,
        jsonBody: JSONObject? = null
    ): Pair<String, String> {
        if (endpoints.isEmpty()) {
            throw IllegalStateException("未配置桌面端同步地址 (LAN / Tailscale)")
        }
        var lastError: Exception? = null
        for (base in endpoints) {
            val url = "$base$pathAndQuery"
            try {
                val client = pinnedClientForEndpoint(url)
                val reqBuilder = Request.Builder().url(url)
                if (!bearerToken.isNullOrBlank()) {
                    reqBuilder.header("Authorization", "Bearer $bearerToken")
                }
                if (method.equals("POST", ignoreCase = true)) {
                    val bodyStr = jsonBody?.toString() ?: "{}"
                    reqBuilder.post(bodyStr.toRequestBody(JSON_MEDIA))
                } else {
                    reqBuilder.get()
                }
                client.newCall(reqBuilder.build()).execute().use { resp ->
                    val respText = resp.body?.string().orEmpty()
                    if (resp.isSuccessful) {
                        return base to respText
                    }
                    // HTTP 4xx auth / protocol errors should be surfaced immediately (no retry on backup)
                    if (resp.code in 400..499) {
                        throw SyncHttpException(resp.code, respText, base)
                    }
                    lastError = SyncHttpException(resp.code, respText, base)
                }
            } catch (e: SyncHttpException) {
                if (e.statusCode in 400..499) {
                    throw e
                }
                lastError = e
            } catch (e: Exception) {
                lastError = e
            }
        }
        throw (lastError ?: IllegalStateException("无法连接桌面同步服务"))
    }

    private fun <T> awaitBridge(
        invoke: ((Result<T>) -> Unit) -> Unit
    ): T {
        val latch = CountDownLatch(1)
        var captured: Result<T>? = null
        invoke { res ->
            captured = res
            latch.countDown()
        }
        if (!latch.await(60, TimeUnit.SECONDS)) {
            throw IllegalStateException("本地引擎响应超时")
        }
        return captured!!.getOrThrow()
    }

    fun pairWithDesktop(
        context: Context,
        primaryUrl: String,
        backupUrl: String,
        pairingCode: String,
        deviceName: String = defaultDeviceName(),
        onResult: (Result<SyncOutcome>) -> Unit
    ) {
        val appCtx = context.applicationContext
        val normPrimary = normalizeEndpoint(primaryUrl)
        val normBackup = normalizeEndpoint(backupUrl)
        val code = pairingCode.trim()
        val endpoints = listOf(normPrimary, normBackup).filter { it.isNotEmpty() }.distinct()
        if (endpoints.isEmpty()) {
            postMain(onResult, Result.failure(IllegalArgumentException("请填写局域网或 Tailscale 同步地址")))
            return
        }
        if (code.length < 4) {
            postMain(onResult, Result.failure(IllegalArgumentException("请输入 6 位配对码")))
            return
        }

        networkExecutor.execute {
            synchronized(syncLock) {
                var mirrorTouched = false
                try {
                    if (getStatus(appCtx).paired) {
                        throw IllegalStateException("当前已配对桌面端，请先点击“解除配对”后再重新配对")
                    }
                    val prefs = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                    val existingDeviceId = prefs.getString(KEY_DEVICE_ID, "").orEmpty()
                    val body = JSONObject().apply {
                        put("pairing_code", code)
                        put("device_name", deviceName.ifBlank { defaultDeviceName() })
                        if (existingDeviceId.isNotEmpty()) {
                            put("device_id", existingDeviceId)
                        }
                    }
                    val (activeUrl, respText) = executeJsonRequest(
                        endpoints = endpoints,
                        pathAndQuery = "/api/sync/pair",
                        method = "POST",
                        jsonBody = body
                    )
                    val obj = JSONObject(respText)
                    if (!obj.optBoolean("ok", false)) {
                        throw IllegalStateException(obj.optString("detail", "配对失败"))
                    }
                    val token = obj.optString("device_token", "")
                    val deviceId = obj.optString("device_id", "")
                    if (token.isBlank() || deviceId.isBlank()) {
                        throw IllegalStateException("桌面端未返回有效设备令牌")
                    }
                    val serverId = obj.optString("server_id", "")
                    val ledgerEpoch = obj.optString("ledger_epoch", "")
                    val resolvedDevName = obj.optString("device_name", deviceName)
                    val devRole = obj.optString("role", "mobile_sync").ifBlank { "mobile_sync" }

                    // Encrypt device token with Android Keystore FIRST so a Keystore error aborts
                    // before touching SQLite mirror state.
                    val (ivB64, cipherB64) = encryptDeviceToken(token)

                    // Install authoritative full snapshot BEFORE committing SharedPreferences pairing
                    // state; roll back SQLite mirror flags if persistence fails.
                    mirrorTouched = true
                    val outcome = installFullSnapshot(
                        appCtx = appCtx,
                        endpoints = endpoints,
                        token = token,
                        serverId = serverId,
                        ledgerEpoch = ledgerEpoch,
                        serverTime = obj.optString("paired_at", ""),
                        activeUrl = activeUrl,
                        deviceRole = devRole
                    )
                    try {
                        saveEncryptedDeviceToken(appCtx, ivB64, cipherB64)
                        val committed = prefs.edit()
                            .putString(KEY_PRIMARY_URL, normPrimary)
                            .putString(KEY_BACKUP_URL, normBackup)
                            .putBoolean(KEY_SYNC_ENABLED, true)
                            .putString(KEY_DEVICE_ID, deviceId)
                            .putString(KEY_DEVICE_NAME, resolvedDevName)
                            .putString(KEY_DEVICE_ROLE, devRole)
                            .putString(KEY_SERVER_ID, serverId)
                            .putString(KEY_LEDGER_EPOCH, outcome.status.ledgerEpoch.ifBlank { ledgerEpoch })
                            .putLong(KEY_LAST_SYNCED_SEQ, outcome.status.lastSyncedSeq)
                            .putString(KEY_LAST_SYNC_AT, outcome.status.lastSyncAt)
                            .putString(KEY_ACTIVE_ENDPOINT, activeUrl)
                            .putString(KEY_LAST_ERROR, "")
                            .commit()
                        if (!committed) {
                            throw IllegalStateException("写入本地同步配置失败")
                        }
                    } catch (persistErr: Exception) {
                        runCatching { unpairLocked(appCtx, purgeOutbox = false) }
                        LocalEngineBridge.clearSyncMetadata(appCtx, purgeOutbox = false) {}
                        throw persistErr
                    }

                    postMain(
                        onResult,
                        Result.success(outcome.copy(status = getStatus(appCtx)))
                    )
                } catch (e: Exception) {
                    if (mirrorTouched) {
                        // Ensure delayed FIFO bridge tasks cannot leave SQLite paired when snapshot/commit failed.
                        runCatching { clearPrefsPairingLocked(appCtx) }
                        LocalEngineBridge.clearSyncMetadata(appCtx, purgeOutbox = false) {}
                    }
                    val msg = friendlyError(e)
                    appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                        .edit()
                        .putString(KEY_LAST_ERROR, msg)
                        .apply()
                    Log.e(TAG, "pairWithDesktop failed: $msg", e)
                    postMain(onResult, Result.failure(IllegalStateException(msg, e)))
                }
            }
        }
    }

    fun syncIfEnabled(
        context: Context,
        onResult: (Result<SyncOutcome>) -> Unit
    ) {
        val status = getStatus(context)
        if (!status.paired || !status.syncEnabled || endpointsFor(context).isEmpty()) {
            postMain(
                onResult,
                Result.success(SyncOutcome(updated = false, status = status, message = "未开启或未配对桌面同步"))
            )
            return
        }
        syncNow(context, forceSnapshot = false, onResult = onResult)
    }

    fun syncNow(
        context: Context,
        forceSnapshot: Boolean = false,
        onResult: (Result<SyncOutcome>) -> Unit
    ) {
        val appCtx = context.applicationContext
        networkExecutor.execute {
            synchronized(syncLock) {
                try {
                    val outcome = performSyncLocked(appCtx, forceSnapshot = forceSnapshot)
                    postMain(onResult, Result.success(outcome))
                } catch (e: Exception) {
                    val msg = friendlyError(e)
                    appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
                        .edit()
                        .putString(KEY_LAST_ERROR, msg)
                        .apply()
                    Log.w(TAG, "syncNow failed: $msg", e)
                    postMain(onResult, Result.failure(IllegalStateException(msg, e)))
                }
            }
        }
    }

    private fun performSyncLocked(appCtx: Context, forceSnapshot: Boolean): SyncOutcome {
        val prefs = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        val token = loadDeviceToken(appCtx)
        val deviceId = prefs.getString(KEY_DEVICE_ID, "").orEmpty()
        if (deviceId.isEmpty() || token.isEmpty()) {
            throw IllegalStateException("设备尚未与桌面端配对")
        }
        val endpoints = endpointsFor(appCtx)
        if (endpoints.isEmpty()) {
            throw IllegalStateException("未配置桌面端同步地址")
        }

        try {
            val (activeUrl, handshakeText) = executeJsonRequest(
                endpoints = endpoints,
                pathAndQuery = "/api/sync/handshake",
                method = "GET",
                bearerToken = token
            )
            val handshake = JSONObject(handshakeText)
            val serverId = handshake.optString("server_id", "")
            var activeEpoch = handshake.optString("ledger_epoch", "")
            val latestSeq = handshake.optLong("latest_seq", 0L)
            val minAvailableSeq = handshake.optLong("min_available_seq", 0L)
            val serverTime = handshake.optString("server_time", "")
            var activeRole = handshake.optString("device_role", "mobile_readonly").ifBlank { "mobile_readonly" }

            val localState = awaitBridge<LocalSyncStateResponse> { cb ->
                LocalEngineBridge.getSyncState(appCtx, cb)
            }
            // P1-01: Never replace a paired ledger with a response from a blank or different server_id
            if (serverId.isBlank()) {
                throw IllegalStateException("桌面端握手缺少 server_id，已拒绝同步以保护本地账本")
            }
            if (localState.paired && localState.desktop_server_id.isNotBlank() && serverId != localState.desktop_server_id) {
                throw IllegalStateException(
                    "桌面端身份不匹配（返回 ${serverId.take(8)}，当前已配对 ${localState.desktop_server_id.take(8)}），已保留现有配对与待推送队列；如确已更换桌面端请先解除配对"
                )
            }

            val roleSaved = awaitBridge<Boolean> { cb ->
                LocalEngineBridge.updateSyncDeviceRole(appCtx, activeRole, cb)
            }
            if (!roleSaved) {
                throw IllegalStateException("同步本地设备角色失败")
            }
            val learned = parseValidatedLearnedEndpoints(handshake)
            if (learned.isNotEmpty()) {
                prefs.edit().putString(KEY_LEARNED_ENDPOINTS, learned.joinToString("\n")).apply()
            }

            var currentSeq = localState.last_synced_seq
            var totalApplied = 0
            var fullInstalled = false
            var latestSnap: SnapshotResponse? = null

            val needFull = forceSnapshot ||
                !localState.paired ||
                localState.desktop_ledger_epoch != activeEpoch ||
                (localState.last_synced_seq < minAvailableSeq && minAvailableSeq > 1L)

            if (needFull) {
                val snapOutcome = installFullSnapshot(
                    appCtx, endpoints, token, serverId, activeEpoch, serverTime, activeUrl, activeRole
                )
                fullInstalled = true
                currentSeq = snapOutcome.status.lastSyncedSeq
                activeEpoch = snapOutcome.status.ledgerEpoch.ifBlank { activeEpoch }
                latestSnap = snapOutcome.snapshot
            } else if (latestSeq > currentSeq) {
                val (pullApplied, newSeq, pulledSnap, recoveredFull) = pullDeltaLoop(
                    appCtx, endpoints, token, serverId, activeEpoch, serverTime, activeUrl, currentSeq, activeRole
                )
                if (recoveredFull) {
                    fullInstalled = true
                    activeEpoch = getStatus(appCtx).ledgerEpoch.ifBlank { activeEpoch }
                }
                totalApplied += pullApplied
                currentSeq = newSeq
                latestSnap = pulledSnap ?: latestSnap
            }

            // Phase 1B: Push queued mobile outbox ops strictly matching activeEpoch in chunks of <= 50
            var pushedAcked = 0
            var pushedConflicts = 0
            var syncErrorMsg = ""
            if (activeRole in setOf("mobile_sync", "mobile_rw")) {
                val outbox = awaitBridge<OutboxSummaryResponse> { cb ->
                    LocalEngineBridge.getPendingOutbox(appCtx, cb)
                }
                val matchingPending = outbox.items.filter {
                    it.status == "PENDING" &&
                        it.server_id.isNotBlank() &&
                        it.server_id == serverId &&
                        it.ledger_epoch.isNotBlank() &&
                        it.ledger_epoch == activeEpoch
                }
                val gson = com.google.gson.Gson()
                for (chunk in matchingPending.chunked(50)) {
                    val pushOpsArr = org.json.JSONArray()
                    chunk.forEach { op ->
                        val opObj = JSONObject().apply {
                            put("op_id", op.op_id)
                            put("device_seq", op.device_seq)
                            put("op_type", op.op_type)
                            put("account", "real")
                            put("base_account_version", op.base_account_version)
                            put("payload", JSONObject(gson.toJson(op.payload ?: emptyMap<String, Any>())))
                        }
                        pushOpsArr.put(opObj)
                    }
                    val pushBody = JSONObject().apply {
                        put("ledger_epoch", activeEpoch)
                        put("operations", pushOpsArr)
                    }
                    var pushSucceeded = false
                    var pushRespText = ""
                    try {
                        val (_, respText) = executeJsonRequest(
                            endpoints = endpoints,
                            pathAndQuery = "/api/sync/push",
                            method = "POST",
                            bearerToken = token,
                            jsonBody = pushBody
                        )
                        pushRespText = respText
                        pushSucceeded = true
                    } catch (e: SyncHttpException) {
                        if (e.statusCode == 409) {
                            // Epoch changed mid-push -> install authoritative snapshot (quarantines stale outbox ops)
                            val snapOutcome = installFullSnapshot(
                                appCtx, endpoints, token, serverId, activeEpoch, serverTime, activeUrl, activeRole
                            )
                            fullInstalled = true
                            currentSeq = snapOutcome.status.lastSyncedSeq
                            activeEpoch = snapOutcome.status.ledgerEpoch.ifBlank { activeEpoch }
                            latestSnap = snapOutcome.snapshot ?: latestSnap
                            break
                        } else if (e.statusCode == 403 && e.bodyText.contains("WRITE_FORBIDDEN")) {
                            // Role downgraded on server: persist mobile_readonly immediately without wiping token
                            activeRole = "mobile_readonly"
                            syncErrorMsg = "桌面端已将该设备调整为只读镜像，暂无法推送变更"
                            val roleSaved = awaitBridge<Boolean> { cb ->
                                LocalEngineBridge.updateSyncDeviceRole(appCtx, activeRole, cb)
                            }
                            if (!roleSaved) {
                                throw IllegalStateException("本地保存只读角色状态失败")
                            }
                            break
                        } else {
                            throw e
                        }
                    }
                    if (pushSucceeded && pushRespText.isNotEmpty()) {
                        val markRes = awaitBridge<OutboxMarkResultResponse> { cb ->
                            LocalEngineBridge.markOutboxPushResults(
                                context = appCtx,
                                pushResponseJson = pushRespText,
                                expectedServerId = serverId,
                                expectedLedgerEpoch = activeEpoch,
                                onResult = cb
                            )
                        }
                        pushedAcked += markRes.acked
                        pushedConflicts += markRes.conflicts + markRes.invalid
                    }
                }
                if (pushedAcked > 0) {
                    val (pull2Applied, seq2, snap2, rec2) = pullDeltaLoop(
                        appCtx, endpoints, token, serverId, activeEpoch, serverTime, activeUrl, currentSeq, activeRole
                    )
                    if (rec2) {
                        fullInstalled = true
                        activeEpoch = getStatus(appCtx).ledgerEpoch.ifBlank { activeEpoch }
                    }
                    totalApplied += pull2Applied
                    currentSeq = seq2
                    latestSnap = snap2 ?: latestSnap
                }
            }

            // Phase 2B: Mirror desktop-authoritative Route B weekly plan, factor state & Shadow P7 read-only
            var strategyUpdated = false
            val remoteStrategyHash = handshake.optString("strategy_mirror_hash", "")
            val localStrategyHash = prefs.getString(KEY_STRATEGY_MIRROR_HASH, "").orEmpty()
            var savedStrategyHash = localStrategyHash
            if (remoteStrategyHash.isNotBlank() && (forceSnapshot || remoteStrategyHash != localStrategyHash)) {
                val (_, mirrorText) = executeJsonRequest(
                    endpoints = endpoints,
                    pathAndQuery = "/api/sync/strategy_mirror",
                    method = "GET",
                    bearerToken = token
                )
                val mirrorObj = JSONObject(mirrorText)
                val mirrorSrv = mirrorObj.optString("server_id", "")
                val mirrorEpoch = mirrorObj.optString("ledger_epoch", "")
                if (mirrorSrv != serverId || mirrorEpoch != activeEpoch) {
                    throw IllegalStateException("策略镜像身份/世代不匹配，已跳过写入")
                }
                awaitBridge<String> { cb ->
                    LocalEngineBridge.installDesktopStrategyMirror(appCtx, mirrorText, cb)
                }
                savedStrategyHash = mirrorObj.optString("mirror_hash", remoteStrategyHash).ifBlank { remoteStrategyHash }
                strategyUpdated = true
            }

            prefs.edit()
                .putString(KEY_SERVER_ID, serverId)
                .putString(KEY_LEDGER_EPOCH, activeEpoch)
                .putString(KEY_DEVICE_ROLE, activeRole)
                .putLong(KEY_LAST_SYNCED_SEQ, currentSeq)
                .putString(KEY_LAST_SYNC_AT, serverTime)
                .putString(KEY_ACTIVE_ENDPOINT, activeUrl)
                .putString(KEY_LAST_ERROR, syncErrorMsg)
                .putString(KEY_STRATEGY_MIRROR_HASH, savedStrategyHash)
                .apply()

            val msg = when {
                syncErrorMsg.isNotBlank() -> syncErrorMsg
                pushedConflicts > 0 -> "同步完成：已确认 $pushedAcked 条，存在 $pushedConflicts 条冲突待处理"
                pushedAcked > 0 -> "已双向同步：推送 $pushedAcked 条操作并更新桌面账本 (seq=$currentSeq)"
                fullInstalled -> "已全量同步桌面账本 (seq=$currentSeq)"
                totalApplied > 0 -> "已增量同步 $totalApplied 条桌面变更 (seq=$currentSeq)"
                strategyUpdated -> "已同步桌面路线B周计划与P7影子状态"
                else -> "桌面账本已是最新 (seq=$currentSeq)"
            }

            return SyncOutcome(
                updated = fullInstalled || totalApplied > 0 || pushedAcked > 0 || pushedConflicts > 0 || strategyUpdated,
                fullSnapshotInstalled = fullInstalled,
                appliedEvents = totalApplied,
                pushedAcked = pushedAcked,
                pushedConflicts = pushedConflicts,
                snapshot = latestSnap,
                status = getStatus(appCtx),
                message = msg
            )
        } catch (e: SyncHttpException) {
            if (e.statusCode == 401 || (e.statusCode == 403 && !e.bodyText.contains("WRITE_FORBIDDEN"))) {
                val fromConfiguredEndpoint = isConfiguredEndpoint(appCtx, e.endpoint)
                if (fromConfiguredEndpoint) {
                    try {
                        // Local-only cleanup (no remote revoke!)
                        unpairLocked(appCtx, purgeOutbox = false)
                    } catch (unpairErr: Exception) {
                        Log.w(TAG, "Failed to preserve/reconcile mirror state after auth failure", unpairErr)
                    }
                    throw IllegalStateException("设备授权已失效或已被桌面端吊销 (HTTP ${e.statusCode})；未同步记录已保留，请重新配对", e)
                }
                // P1-02: Unverified fallback/learned endpoint auth failure preserves pairing
                throw IllegalStateException("备用同步地址鉴权失败 (HTTP ${e.statusCode})，已保留当前配对等待主地址复核", e)
            }
            throw e
        }
    }

    private data class PullLoopResult(
        val appliedCount: Int,
        val lastSeq: Long,
        val snapshot: SnapshotResponse?,
        val recoveredFull: Boolean
    )

    private fun pullDeltaLoop(
        appCtx: Context,
        endpoints: List<String>,
        token: String,
        serverId: String,
        ledgerEpoch: String,
        serverTime: String,
        activeUrl: String,
        startSeq: Long,
        deviceRole: String
    ): PullLoopResult {
        var currentSeq = startSeq
        var totalApplied = 0
        var latestSnap: SnapshotResponse? = null
        var hasMore = true
        var safetyPages = 0
        while (hasMore && safetyPages < 40) {
            safetyPages += 1
            val pullJson = try {
                val (_, text) = executeJsonRequest(
                    endpoints = endpoints,
                    pathAndQuery = "/api/sync/pull?since_seq=$currentSeq&expected_epoch=$ledgerEpoch&limit=500",
                    method = "GET",
                    bearerToken = token
                )
                text
            } catch (e: SyncHttpException) {
                if (e.statusCode == 409 || e.statusCode == 410) {
                    val full = installFullSnapshot(
                        appCtx, endpoints, token, serverId, ledgerEpoch, serverTime, activeUrl, deviceRole
                    )
                    return PullLoopResult(0, full.status.lastSyncedSeq, full.snapshot, true)
                }
                throw e
            }

            val applyRes = awaitBridge<LocalSyncApplyResponse> { cb ->
                LocalEngineBridge.applyDesktopSyncEvents(appCtx, pullJson, cb)
            }
            if (applyRes.needs_full_snapshot) {
                val full = installFullSnapshot(
                    appCtx, endpoints, token, serverId, ledgerEpoch, serverTime, activeUrl, deviceRole
                )
                return PullLoopResult(0, full.status.lastSyncedSeq, full.snapshot, true)
            }
            totalApplied += applyRes.applied_count
            currentSeq = applyRes.last_synced_seq
            latestSnap = applyRes.snapshot ?: latestSnap
            hasMore = applyRes.has_more
        }
        return PullLoopResult(totalApplied, currentSeq, latestSnap, false)
    }

    private fun installFullSnapshot(
        appCtx: Context,
        endpoints: List<String>,
        token: String,
        serverId: String,
        ledgerEpoch: String,
        serverTime: String,
        activeUrl: String,
        deviceRole: String = "mobile_readonly"
    ): SyncOutcome {
        val (snapEndpoint, snapText) = executeJsonRequest(
            endpoints = endpoints,
            pathAndQuery = "/api/sync/snapshot?trades_limit=200",
            method = "GET",
            bearerToken = token
        )
        val snapObj = JSONObject(snapText)
        val snapServerId = snapObj.optString("server_id", "")
        if (snapServerId.isBlank() || snapServerId != serverId) {
            throw IllegalStateException("快照 server_id 与握手身份不一致，已拒绝安装")
        }
        snapObj.put("device_role", deviceRole)
        val injectedSnap = snapObj.toString()
        val applyRes = awaitBridge<LocalSyncApplyResponse> { cb ->
            LocalEngineBridge.installDesktopSyncSnapshot(appCtx, injectedSnap, cb)
        }
        val prefs = appCtx.getSharedPreferences(SYNC_PREFS, Context.MODE_PRIVATE)
        prefs.edit()
            .putString(KEY_SERVER_ID, serverId)
            .putString(KEY_LEDGER_EPOCH, applyRes.ledger_epoch.ifBlank { ledgerEpoch })
            .putString(KEY_DEVICE_ROLE, deviceRole)
            .putLong(KEY_LAST_SYNCED_SEQ, applyRes.last_synced_seq)
            .putString(KEY_LAST_SYNC_AT, serverTime)
            .putString(KEY_ACTIVE_ENDPOINT, snapEndpoint.ifBlank { activeUrl })
            .putString(KEY_LAST_ERROR, "")
            .apply()

        return SyncOutcome(
            updated = true,
            fullSnapshotInstalled = true,
            appliedEvents = 0,
            snapshot = applyRes.snapshot,
            status = getStatus(appCtx),
            message = "已全量同步桌面账本 (seq=${applyRes.last_synced_seq})"
        )
    }

    private fun friendlyError(e: Exception): String {
        if (e is SyncHttpException) {
            val detail = try {
                JSONObject(e.bodyText).optString("detail", e.bodyText)
            } catch (_: Exception) {
                e.bodyText
            }
            return "桌面同步异常 (HTTP ${e.statusCode}): $detail"
        }
        return e.message ?: "桌面同步连接失败"
    }
}
