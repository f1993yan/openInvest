package com.f1993yan.openInvest.network

import android.content.Context

/**
 * Compatibility facade forwarding single-symbol local committee calls to LocalEngineBridge
 * (100% local execution, zero server connections).
 */
object LocalCommitteeRunner {
    fun runCommitteeLocally(
        context: Context,
        symbol: String,
        name: String,
        market: String,
        sector: String,
        industry: String,
        @Suppress("UNUSED_PARAMETER") positionPct: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") targetPositionPct: Double? = null,
        @Suppress("UNUSED_PARAMETER") cost: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") currentPrice: Double? = null,
        @Suppress("UNUSED_PARAMETER") totalAssets: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") cash: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") holdingsJson: String = "[]",
        @Suppress("UNUSED_PARAMETER") newsBrief: String = "",
        @Suppress("UNUSED_PARAMETER") minLotSize: Int = 100,
        @Suppress("UNUSED_PARAMETER") tPlus1: Boolean = true,
        @Suppress("UNUSED_PARAMETER") availableCash: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") t2PendingCash: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") optimizerReviewEnabled: Boolean = true,
        @Suppress("UNUSED_PARAMETER") maxDebateRounds: Int = 4,
        @Suppress("UNUSED_PARAMETER") changePct: Double = 0.0,
        @Suppress("UNUSED_PARAMETER") ma20: Double? = null,
        @Suppress("UNUSED_PARAMETER") ma120: Double? = null,
        @Suppress("UNUSED_PARAMETER") atrPct: Double? = null,
        onResult: (Result<CommitteeStatusResponse>) -> Unit
    ) {
        LocalEngineBridge.runSingleAnalysis(
            context = context,
            symbol = symbol,
            name = name,
            market = market,
            sector = sector,
            industry = industry,
            onResult = onResult
        )
    }
}
