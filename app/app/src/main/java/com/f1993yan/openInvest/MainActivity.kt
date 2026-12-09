package com.f1993yan.openInvest

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Scaffold
import androidx.compose.ui.Modifier
import com.f1993yan.openInvest.network.LocalEngineBridge
import com.f1993yan.openInvest.ui.theme.OpenInvestTheme

class MainActivity : ComponentActivity() {
    companion object {
        var pendingTradeSymbol: String? = null
        var pendingTradeVerdict: String? = null
        var pendingTradeSuggestedAlloc: Double = 0.0
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        DynamicIslandManager.init(this)
        handleIntent(intent)

        // Start Chaquopy Python and initialize standalone local engine
        LocalEngineBridge.ensureInitialized(this)

        enableEdgeToEdge()
        setContent {
            OpenInvestTheme {
                Scaffold(modifier = Modifier.fillMaxSize()) { innerPadding ->
                    MainScreen(
                        modifier = Modifier.padding(innerPadding)
                    )
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIntent(intent)
    }

    private fun handleIntent(intent: Intent?) {
        if (intent != null && intent.action == "com.f1993yan.openInvest.ACTION_EXECUTE_TRADE") {
            pendingTradeSymbol = intent.getStringExtra("symbol")
            pendingTradeVerdict = intent.getStringExtra("verdict")
            pendingTradeSuggestedAlloc = intent.getDoubleExtra("suggestedAlloc", 0.0)
            android.util.Log.d("MainActivity", "Parsed execution request: $pendingTradeSymbol $pendingTradeVerdict")
        }
    }

    override fun onResume() {
        super.onResume()
        DynamicIslandManager.onAppForeground(this)
    }

    override fun onPause() {
        super.onPause()
        DynamicIslandManager.onAppBackground(this)
    }
}
