"""User-facing synthesis for committee, optimizer and LLM review outputs.

The deterministic optimizer remains the executable authority. LLM review is
treated as weak audit evidence: it can explain, caution, or flag a conflict, but
it should not create a second competing final decision in the UI.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


ACTION_LABELS = {
    "BUY": "买入",
    "ACCUMULATE": "小幅加仓",
    "HOLD": "观察/持有",
    "WAIT": "等待",
    "TRIM": "减仓",
    "SELL": "卖出",
}


@dataclass(frozen=True)
class DecisionSynthesis:
    final_action: str
    action_label: str
    decision_level: str
    primary_reason: str
    confidence: float
    evidence: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    risk_warnings: List[str] = field(default_factory=list)
    user_strategy: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def audit_text(self) -> str:
        return (
            "\n\n[DECISION_SYNTHESIS]\n"
            f"final_action={self.final_action} level={self.decision_level} confidence={self.confidence:.2f}\n"
            f"primary_reason={self.primary_reason}\n"
            f"evidence={' | '.join(self.evidence)}\n"
            f"risk_warnings={' | '.join(self.risk_warnings)}\n"
            f"conflicts={' | '.join(self.conflicts)}\n"
            f"user_strategy={self.user_strategy}"
        )


def synthesize_decision(
    *,
    symbol: str,
    name: str = "",
    optimizer: Any = None,
    parsed: Optional[Dict[str, Any]] = None,
    entry_exit_points: Optional[Dict[str, Any]] = None,
    right_side_gate: Optional[Dict[str, Any]] = None,
    position_exit_policy: Optional[Dict[str, Any]] = None,
    optimizer_review: str = "",
    current_price: Optional[float] = None,
    is_holding: bool = False,
    execution_blocked: bool = False,
    execution_block_reason: str = "",
    portfolio_optimizer: Optional[Dict[str, Any]] = None,
) -> DecisionSynthesis:
    parsed = parsed or {}
    entry_exit_points = entry_exit_points or {}
    right_side_gate = right_side_gate or {}
    _ = position_exit_policy
    position_exit_policy = {}
    optimizer_action = str(getattr(optimizer, "verdict", "") or "").upper()
    parsed_action = str(parsed.get("verdict") or "").upper()
    final_action = parsed_action or optimizer_action or "HOLD"
    if execution_blocked:
        final_action = "HOLD"
    confidence = float(getattr(optimizer, "confidence", parsed.get("confidence", 0.0)) or 0.0)
    alloc = float(getattr(optimizer, "alloc_cny", parsed.get("alloc_cny", 0.0)) or 0.0)
    level = _decision_level(final_action, alloc, execution_blocked)

    evidence: List[str] = []
    conflicts: List[str] = []
    risk_warnings: List[str] = []
    llm_conclusion = _review_conclusion(optimizer_review)
    llm_one_line = _extract_prefixed(optimizer_review, "ONE_LINE")
    llm_flags = _extract_flags(optimizer_review)
    expected_return = getattr(optimizer, "expected_return_pct", None)
    p_directional = getattr(optimizer, "p_directional", None)
    behavioral_model = str(getattr(optimizer, "behavioral_model", "none") or "none")
    behavioral_low_confidence = bool(getattr(optimizer, "behavioral_low_confidence", True))
    if behavioral_model != "none":
        factor_score = _safe_float(getattr(optimizer, "behavioral_factor_score", 0.0))
        target_weight = _safe_float(getattr(optimizer, "behavioral_target_weight_pct", 0.0))
        selected = bool(getattr(optimizer, "behavioral_selected", False))
        factor_weight = _safe_float(getattr(optimizer, "behavioral_optimizer_weight", 0.0))
        trailing_return = _safe_float(getattr(optimizer, "behavioral_trailing_3m_return_pct", 0.0))
        trailing_hit = _safe_float(getattr(optimizer, "behavioral_trailing_3m_hit_rate", 0.5))
        trailing_n = int(_safe_float(getattr(optimizer, "behavioral_trailing_3m_sample_size", 0)))
        status = "入选前四" if selected else "未进入前四"
        evidence.append(f"A股行为因子 {factor_score:.1f}分，{status}，目标仓位 {target_weight:.1f}%")
        evidence.append(
            f"近3月因子收益 {trailing_return:+.1f}%，命中 {trailing_hit * 100:.0f}%"
            f"(n={trailing_n})，优化权重 {factor_weight:.2f}"
        )
        if behavioral_low_confidence:
            risk_warnings.append("A股行为因子横截面或历史样本不足，本轮使用低置信度兼容结果")
    hk_spatio_model = str(getattr(optimizer, "hk_spatio_model", "none") or "none")
    if hk_spatio_model != "none":
        factor_score = _safe_float(getattr(optimizer, "hk_spatio_factor_score", 0.0))
        target_weight = _safe_float(getattr(optimizer, "hk_spatio_target_weight_pct", 0.0))
        selected = bool(getattr(optimizer, "hk_spatio_selected", False))
        factor_weight = _safe_float(getattr(optimizer, "hk_spatio_optimizer_weight", 0.0))
        status = "入选前四" if selected else "未进入前四"
        evidence.append(
            f"港股时空动量 {factor_score:.1f}分，{status}，目标仓位 {target_weight:.1f}%"
        )
        evidence.append(f"港股模型优化权重 {factor_weight:.2f}，每20个交易日更新目标")
        if bool(getattr(optimizer, "hk_spatio_low_confidence", True)):
            risk_warnings.append("港股时空动量横截面或历史样本不足，本轮暂停交易")
    rr = _safe_float(entry_exit_points.get("reward_risk_ratio"))
    if expected_return is not None:
        evidence.append(f"优化器30日预期收益 {float(expected_return):+.1f}%")
    if p_directional is not None:
        evidence.append(f"方向胜率估计 {float(p_directional) * 100:.0f}%")
    if rr > 0:
        evidence.append(f"当前买卖点盈亏比 {rr:.1f}")
    if right_side_gate:
        gate_text = "右侧趋势通过" if right_side_gate.get("allow") else "右侧趋势未通过"
        reason = str(right_side_gate.get("reason") or "")
        evidence.append(f"{gate_text}{f'({reason})' if reason else ''}")
    if llm_one_line:
        evidence.append(f"LLM审核: {llm_one_line}")

    llm_conflicts = {
        ("reject", "BUY"),
        ("reject", "ACCUMULATE"),
        ("caution", "BUY"),
        ("caution", "ACCUMULATE"),
        ("approve", "SELL"),
        ("approve", "TRIM"),
    }
    if (llm_conclusion, final_action) in llm_conflicts:
        conflicts.append(f"LLM审核为{llm_conclusion}，但确定性优化器给出{ACTION_LABELS.get(final_action, final_action)}")
    if optimizer_action and optimizer_action != final_action:
        conflicts.append(f"优化器原始动作{ACTION_LABELS.get(optimizer_action, optimizer_action)}，执行保护后最终为{ACTION_LABELS.get(final_action, final_action)}")
    if execution_blocked:
        risk_warnings.append(f"执行保护已拦截: {execution_block_reason or '交易约束'}")
    risk_warnings.extend(llm_flags[:3])
    if not right_side_gate.get("allow") and final_action in {"BUY", "ACCUMULATE"}:
        risk_warnings.append("右侧趋势尚未确认，买入必须等待触发价")
    primary_reason = _primary_reason(final_action, level, evidence, risk_warnings)
    strategy = _strategy_text(
        final_action=final_action,
        current_price=current_price,
        entry_exit_points=entry_exit_points,
        is_holding=is_holding,
        execution_blocked=execution_blocked,
    )
    if portfolio_optimizer:
        rank = int(portfolio_optimizer.get("retention_rank") or 0)
        in_plan = portfolio_optimizer.get("selected")
        membership = "入选本周账户组合" if in_plan else "未入选本周账户组合"
        if rank:
            membership = f"本周因子第{rank}名，" + ("老持仓保留" if in_plan and rank > 4 else membership)
        evidence = [
            f"组合目标仓位 {float(portfolio_optimizer.get('target_weight_pct', 0)):.1f}%",
            membership,
        ]
        if expected_return is not None and portfolio_optimizer.get("selected"):
            evidence.append(f"因子20日预期收益 {float(expected_return):+.1f}%")
        if portfolio_optimizer.get("data_as_of"):
            evidence.append(f"组合风险数据截至 {portfolio_optimizer['data_as_of']}")
        if right_side_gate and optimizer_action in {"BUY", "ACCUMULATE"}:
            evidence.append("新建仓趋势条件通过" if right_side_gate.get("allow") else "等待新建仓趋势条件通过")
        reason = str(portfolio_optimizer.get("reason") or "")
        if reason == "outside_retention_exit":
            primary_reason = ("本周组合名额已满，按排名退出" if rank else
                              "未进本周合格前七，按组合计划卖出")
        elif reason == "outside_top4_exit":
            primary_reason = "已退出本周前四，按组合计划卖出并腾出资金"
        elif final_action in {"BUY", "ACCUMULATE", "TRIM", "SELL"}:
            primary_reason = "按本周组合计划调仓，已计入交易成本和整体风险"
        elif reason == "weekly_plan_complete":
            primary_reason = "本周计划已完成，等待下一次调仓"
        else:
            primary_reason = {
                "a_share_t1_wait": "当天买入的A股暂不可卖，等待下一交易日",
                "waiting_for_cash_or_board_lot": "等待可用现金或满足一手交易单位",
                "waiting_for_effective_time": "组合计划尚未到生效时间",
                "market_closed": "当前休市，开盘后继续检查组合计划",
                "weekly_plan_expired": "等待本周新组合计划",
                "portfolio_plan_not_ready": "组合计划尚未生成，暂不交易",
                "portfolio_plan_unavailable": "组合计划不可用，暂不交易",
                "stale_quote": "行情已过期，等待最新报价",
                "limit_down_sell_blocked": "当前接近跌停，等待可卖条件满足",
                "waiting_for_mode_plan": "交易模式已切换，等待新组合计划",
                "retention_requires_holding": "第五至第七名只保留已有持仓，不能新开仓",
                "missing_price": "缺少有效报价，暂不交易",
            }.get(reason, "等待组合计划和交易条件满足")
        strategy = "先完成卖出，再按实际到账现金买入；本周已完成的订单不自动重建。"
    return DecisionSynthesis(
        final_action=final_action,
        action_label=ACTION_LABELS.get(final_action, final_action),
        decision_level=level,
        primary_reason=primary_reason,
        confidence=round(max(0.0, min(1.0, confidence)), 4),
        evidence=evidence[:5],
        conflicts=conflicts[:3],
        risk_warnings=_dedupe(risk_warnings)[:4],
        user_strategy=strategy,
    )


def _decision_level(final_action: str, alloc: float, execution_blocked: bool) -> str:
    if execution_blocked:
        return "blocked"
    if final_action in {"BUY", "ACCUMULATE", "TRIM", "SELL"} and abs(alloc) > 0:
        return "action_candidate"
    if final_action in {"BUY", "ACCUMULATE", "TRIM", "SELL"}:
        return "watch_trigger"
    return "watch"


def _primary_reason(action: str, level: str, evidence: List[str], warnings: List[str]) -> str:
    if level == "blocked":
        return warnings[0] if warnings else "交易约束已拦截，当前不执行"
    if evidence:
        return evidence[0]
    if action in {"BUY", "ACCUMULATE"}:
        return "有买入倾向，但需要价格触发确认"
    if action in {"TRIM", "SELL"}:
        return "有卖出/降风险倾向，关注纪律线是否触发"
    return "暂无明确优势，继续观察"


def _strategy_text(
    *,
    final_action: str,
    current_price: Optional[float],
    entry_exit_points: Dict[str, Any],
    is_holding: bool,
    execution_blocked: bool,
) -> str:
    if execution_blocked:
        return "本轮不执行，等下一轮监控或人工确认。"
    price = _safe_float(current_price)
    pullback = _safe_float(entry_exit_points.get("buy_pullback_price"))
    breakout = _safe_float(entry_exit_points.get("buy_breakout_price"))
    stop = _safe_float(entry_exit_points.get("stop_loss_price"))
    take = _safe_float(entry_exit_points.get("take_profit_price"))
    if final_action in {"BUY", "ACCUMULATE"}:
        if price and pullback and price > pullback * 1.03:
            return f"不追高，优先等回踩接近{pullback:.2f}；若放量站上{breakout:.2f}再按小仓试错。"
        return f"只有价格仍在买点附近才执行，买入后用{stop:.2f}作为风险线。"
    if final_action in {"TRIM", "SELL"}:
        if is_holding:
            return f"持仓优先看{stop:.2f}风险线和{take:.2f}止盈线，触发后按手数执行。"
        return "当前无持仓，卖出结论只作为风险提示。"
    return "先观察，不主动交易；等待价格接近买点、止损点或趋势闸门重新确认。"


def _review_conclusion(text: str) -> str:
    value = _extract_prefixed(text, "CONCLUSION").lower()
    if value.startswith("reject"):
        return "reject"
    if value.startswith("caution"):
        return "caution"
    if value.startswith("approve") or value.startswith("keep"):
        return "approve"
    return ""


def _extract_prefixed(text: str, key: str) -> str:
    match = re.search(rf"{re.escape(key)}:\s*(.+?)(?=\s+[A-Z_]+:|$)", text or "", re.S)
    return match.group(1).strip() if match else ""


def _extract_flags(text: str) -> List[str]:
    raw = _extract_prefixed(text, "RISK_FLAGS")
    if not raw:
        return []
    return [item.strip(" ，,;；") for item in re.split(r"[,，;；]", raw) if item.strip(" ，,;；")]


def _safe_float(value: Any, default: Any = 0.0) -> Any:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _dedupe(items: List[str]) -> List[str]:
    out: List[str] = []
    for item in items:
        item = str(item or "").strip()
        if item and item not in out:
            out.append(item)
    return out


__all__ = ["DecisionSynthesis", "synthesize_decision"]
