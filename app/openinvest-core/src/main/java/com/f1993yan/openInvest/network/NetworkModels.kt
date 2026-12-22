package com.f1993yan.openInvest.network

data class SnapshotResponse(
    val version: Int,
    val generated_at: String?,
    val round_time: String?,
    val cash_cny: Double,
    val total_assets_cny: Double,
    val t2_pending_cash_cny: Double = 0.0,
    val total_cash_cny: Double = 0.0,
    val allocation_model: String? = null,
    val shadow_model: String? = null,
    val counts: Map<String, Int>?,
    val rows: List<HoldingRow>?
)

data class PortfolioOptimizerInfo(
    val model: String? = null,
    val account: String? = null,
    val plan_revision: String? = null,
    val membership_policy: String? = null,
    val retention_rank: Int? = null,
    val verdict: String? = null,
    val units: Double? = null,
    val alloc_cny: Double? = null,
    val target_weight_pct: Double? = null,
    val remaining_units: Double? = null,
    val reason: String? = null,
    val selected: Boolean? = null,
)

data class HoldingRow(
    val symbol: String,
    val name: String,
    val market: String,
    val sector: String? = null,
    val industry: String? = null,
    val min_lot_size: Int = 100,
    val units: Double = 0.0,
    val is_holding: Boolean = false,
    val position_pct: Double = 0.0,
    val target_position_pct: Double? = null,
    val cost: Double = 0.0,
    val price: HoldingRowPrice,
    val state: String,
    val buy_criteria: BuyCriteria? = null,
    val exit_points: ExitPoints? = null,
    val fundamental: Fundamental? = null,
    val technical: Technical? = null,
    val operation: Operation? = null,
    val llm_review: LlmReview? = null,
    val behavioral_factor: BehavioralFactor? = null,
    val hk_spatio_factor: HkSpatioFactor? = null,
    val portfolio_optimizer: PortfolioOptimizerInfo? = null,
    val error: String? = null,
    val success: Boolean = true,
    var _is_resolving: Boolean = false
)

data class HoldingRowPrice(
    val current: Double,
    val prev_close: Double,
    val change_pct: Double,
    val name: String? = null
)

data class BuyCriteria(
    val pullback_price: Double? = null,
    val breakout_price: Double? = null,
    val reentry_price: Double? = null,
    val reward_risk_ratio: Double? = null,
    val reason: String? = null
)

data class ExitPoints(
    val stop_loss_price: Double? = null,
    val take_profit_price: Double? = null,
    val trim_price: Double? = null
)

data class Fundamental(
    val model: String? = null,
    val score: Double? = null,
    val coverage: Double? = null,
    val anchor_multiplier: Double? = null
)

data class Technical(
    val regime: String? = null,
    val quant_view: String? = null,
    val market_data_excerpt: String? = null,
    val entry_exit_model: String? = null,
    val low_confidence: Boolean? = null,
    val atr_pct: Double? = null,
    val expected_return_pct: Double? = null,
    val ma20: Double? = null,
    val ma120: Double? = null
)

data class Operation(
    val status: String? = null,
    val reason: String? = null,
    val verdict: String? = null,
    val confidence: Double? = null,
    val suggested_alloc_cny: Double? = null,
    val optimizer_lots: Int? = null,
    val llm_review_lots: Int? = null,
    val alert_score: Double? = null,
    val confirmed: Boolean? = null,
    val llm_conflict: Boolean? = null,
    val execution_blocked: Boolean? = null,
    val triggers: List<TriggerItem>? = null
)

data class TriggerItem(
    val side: String? = null,
    val kind: String? = null,
    val level: Double? = null,
    val price: Double? = null
)

data class LlmReview(
    val conclusion: String? = null,
    val one_line: String? = null,
    val risk_note: String? = null,
    val execution_plan: String? = null,
    val raw_excerpt: String? = null
)

data class BehavioralFactor(
    val model_key: String? = null,
    val score: Double? = null,
    val expected_return_pct: Double? = null,
    val target_weight_pct: Double? = null,
    val eligible: Boolean? = null,
    val selected: Boolean? = null,
    val low_confidence: Boolean? = null,
    val optimizer_weight: Double? = null,
    val trailing_3m_factor_return_pct: Double? = null,
    val trailing_3m_hit_rate: Double? = null,
    val trailing_3m_sample_size: Int? = null,
    val selection_scope: String? = null,
    val represents_account_holding: Boolean? = null,
)

data class HkSpatioFactor(
    val model_key: String? = null,
    val score: Double? = null,
    val expected_return_pct: Double? = null,
    val target_weight_pct: Double? = null,
    val eligible: Boolean? = null,
    val selected: Boolean? = null,
    val low_confidence: Boolean? = null,
    val sample_size: Int? = null,
    val optimizer_weight: Double? = null,
    val rebalance_sessions: Int? = null,
    val selection_scope: String? = null,
    val represents_account_holding: Boolean? = null,
)

// Daily Stock Selection Models
data class DailySelectionResponse(
    val stocks: List<SelectionStock>? = null,
    val message: String? = null,
    val generated_at: String? = null
)

data class SelectionStock(
    val symbol: String,
    val name: String?,
    val score: Double?,
    val sector: String?,
    val reasons: List<String>?,
    val money_flow_score: Double?,
    val fundamental_score: Double?,
    val tape: Map<String, Any>?,
    val trend: Map<String, Any>?,
    val entry_plan: EntryPlan?,
    val path_distribution: Map<String, Any>?,
    val risk_defense: Map<String, Any>?,
    val calibration: Map<String, Any>?
)

data class EntryPlan(
    val action: String?,
    val trigger_price: Double?,
    val stop_loss_price: Double?,
    val note: String?
)

// Weekend / Local News Models
data class WeekendNewsResponse(
    val cards: List<NewsCard>?,
    val source: String?
)

data class NewsCard(
    val title: String,
    val sector: String,
    val logic: String,
    val heat_score: Double,
    val freshness_score: Double,
    val leaders: List<NewsLeader>?,
    val risk_note: String
)

data class NewsLeader(
    val symbol: String?,
    val name: String?,
    val code: String?,
    val reason: String?
)

// Local Engine & Committee Models
data class AlertTrigger(
    val side: String? = null,
    val kind: String? = null,
    val level: Double? = null,
    val price: Double? = null
)

data class ConfirmedAlert(
    val symbol: String = "",
    val name: String = "",
    val current_price: Double = 0.0,
    val triggers: List<AlertTrigger>? = null,
    val matched_sides: List<String>? = null
)

data class LocalRefreshResult(
    val success: Boolean = false,
    val snapshot: SnapshotResponse? = null,
    val confirmed_alerts: List<ConfirmedAlert>? = null,
    val shadow_alert: String? = null,
    val error: String? = null
)

data class DailyCurvePoint(
    val date: String = "",
    val live_equity: Double = 0.0,
    val shadow_equity: Double = 0.0,
    val live_return_pct: Double = 0.0,
    val shadow_return_pct: Double = 0.0,
    val diff_pp: Double = 0.0,
    val incomplete: Boolean = false
)

data class AllocationProgress(
    val target_units: Double,
    val executed_units: Double
)

data class HoldingDiffItem(
    val symbol: String = "",
    val name: String = "",
    val market: String = "a",
    val live_units: Double = 0.0,
    val shadow_units: Double = 0.0,
    val units_diff: Double = 0.0,
    val live_progress: AllocationProgress? = null,
    val shadow_progress: AllocationProgress? = null,
    val live_weight_pct: Double = 0.0,
    val shadow_weight_pct: Double = 0.0,
    val weight_diff_pp: Double = 0.0,
    val live_market_value: Double = 0.0,
    val shadow_market_value: Double = 0.0,
    val price: Double = 0.0,
    val change_pct: Double = 0.0,
    val route_b_selected: Boolean = false,
    val p7_selected: Boolean = false,
    val p7_retention_rank: Int = 0,
    val status: String = "same",
    val status_label: String = "",
    val explanation: String = ""
)

data class ModelTargetItem(
    val symbol: String = "",
    val name: String = "",
    val selected: Boolean = false,
    val retention_rank: Int = 0,
    val target_weight_pct: Double = 0.0
)

data class CvExposureInfo(
    val available: Boolean = false,
    val triggered: Boolean = false,
    val fallback: Boolean = false,
    val limit_pct: Double = 95.0,
    val cash_reserve_floor_pct: Double = 5.0,
    val sigma20_pct: Double = 0.0,
    val sigma252_pct: Double = 0.0,
    val p80_pct: Double = 0.0,
    val as_of: String = ""
)

data class OperationDiffItem(
    val date: String = "",
    val time: String = "",
    val week: String = "",
    val live_summary: String = "",
    val shadow_summary: String = "",
    val diff_note: String = ""
)

data class RouteBVsP7ComparisonResponse(
    val success: Boolean = false,
    val error: String? = null,
    val initialized: Boolean = false,
    val waiting_message: String = "",
    val can_start: Boolean = false,
    val primary_model: String = "ashare_e30_cv_iv_v1",
    val primary_label: String = "路线B (E30 + CV风控 + IV-NTZ)",
    val shadow_model: String = "ashare_transaction_cost_regularized_v1",
    val shadow_label: String = "原生产P7 (行为因子 + Top7保留)",
    val start_date: String = "",
    val end_date: String = "",
    val completed_cycles: Int = 0,
    val target_cycles: Int = 4,
    val initial_equity_cny: Double = 0.0,
    val live_equity_cny: Double = 0.0,
    val shadow_equity_cny: Double = 0.0,
    val live_return_pct: Double = 0.0,
    val shadow_return_pct: Double = 0.0,
    val return_diff_pp: Double = 0.0,
    val live_max_dd_pct: Double = 0.0,
    val shadow_max_dd_pct: Double = 0.0,
    val dd_diff_pp: Double = 0.0,
    val live_cash_cny: Double = 0.0,
    val shadow_cash_cny: Double = 0.0,
    val live_trades: Int = 0,
    val shadow_trades: Int = 0,
    val below_expectation: Boolean = false,
    val reasons: List<String>? = null,
    val daily_curve: List<DailyCurvePoint>? = null,
    val holding_diffs: List<HoldingDiffItem>? = null,
    val route_b_targets: List<ModelTargetItem>? = null,
    val p7_targets: List<ModelTargetItem>? = null,
    val cv_exposure: CvExposureInfo? = null,
    val summary_notes: List<String>? = null,
    val operation_diffs: List<OperationDiffItem>? = null,
    val authoritative_source: String? = null,
    val strategy_mirror_at: String? = null
)

data class SymbolSearchItem(
    val symbol: String = "",
    val shortname: String? = null,
    val market: String = "a",
    val kind: String? = null
)

data class CommitteeStatusResponse(
    val task_id: String,
    val status: String,
    val phase: String,
    val started_at: String,
    val ended_at: String?,
    val error: String?,
    val progress: Double?,
    val output: String?,
    val verdict: String?,
    val symbols: List<String>?,
    val debate_summary: String?,
    val final_verdicts: Map<String, Any>?,
    val events: List<Map<String, Any>>?,
    val result: Map<String, Any>?,
    var rawJsonResult: String? = null
)

data class ConfigResponse(
    val ok: Boolean,
    val message: String
)

data class LocalSyncStateResponse(
    val success: Boolean = false,
    val error: String? = null,
    val paired: Boolean = false,
    val device_role: String = "mobile_readonly",
    val desktop_server_id: String = "",
    val desktop_ledger_epoch: String = "",
    val last_synced_seq: Long = 0L,
    val desktop_account_version: Int = 0,
    val last_synced_at: String = "",
    val cash_cny: Double = 0.0,
    val t2_pending_cash_cny: Double = 0.0,
    val holdings_count: Int = 0,
    val watchlist_count: Int = 0,
    val pending_outbox_count: Int = 0,
    val conflict_outbox_count: Int = 0,
    val strategy_mirror_hash: String = "",
    val strategy_mirror_at: String = ""
)

data class LocalSyncApplyResponse(
    val success: Boolean = false,
    val error: String? = null,
    val needs_full_snapshot: Boolean = false,
    val applied_count: Int = 0,
    val last_synced_seq: Long = 0L,
    val account_version: Int = 0,
    val ledger_epoch: String = "",
    val has_more: Boolean = false,
    val snapshot: SnapshotResponse? = null
)

data class OutboxOpItem(
    val op_id: String = "",
    val device_seq: Long = 0L,
    val op_type: String = "",
    val base_account_version: Int = 1,
    val server_id: String = "",
    val ledger_epoch: String = "",
    val payload: Map<String, Any>? = null,
    val status: String = "PENDING",
    val error_code: String = "",
    val error_message: String = "",
    val retry_count: Int = 0,
    val created_at: String = "",
    val updated_at: String = ""
)

data class OutboxSummaryResponse(
    val success: Boolean = false,
    val error: String? = null,
    val ledger_epoch: String = "",
    val device_role: String = "mobile_readonly",
    val pending_count: Int = 0,
    val conflict_count: Int = 0,
    val invalid_count: Int = 0,
    val items: List<OutboxOpItem> = emptyList()
)

data class OutboxMarkResultResponse(
    val success: Boolean = false,
    val error: String? = null,
    val acked: Int = 0,
    val conflicts: Int = 0,
    val invalid: Int = 0
)
