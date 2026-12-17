# A 股行为因子生产基座

[← 回 Wiki 索引](README.md)

## 1. 解决什么问题

旧 A 股确定性回退把 regime、30 日动量、MA20/MA120、价格分位、RSI 和弱 LLM 先验直接相加。历史对照中它容易产生高换手，且单标的技术信号不能回答“当前横截面应该持有哪些股票”。

桌面监控默认使用路线 B 的 `ashare_e30_v1`。P7 对照与日度选股仍使用 `a_share_behavioral_v1`。两者都做横截面排名，具体下单股数由[账户组合计划](18-transaction-cost-portfolio.md)确定。默认 `algorithm_only` 不调用 LLM；`INVEST_COMMITTEE_MODE=llm` 可开启解释，但不能覆盖组合剩余订单。Android Chaquopy 本地仍使用旧单股优化器。

## 2. 因子公式

同一截面内，`Rank` 表示从低到高的百分位。原版 `a_share_behavioral_v1` 使用以下价格动量和行为分数：

```text
Momentum = 0.35 Rank(R60)
         + 0.30 Rank(R120)
         + 0.20 Rank(R252)
         + 0.15 Rank(R20)

BehavioralScore = 0.65 Momentum
                + 0.25 Rank(-VolumeMean20 / VolumeMean120)
                + 0.10 Rank(-Volatility20)
```

路线 B 在动量部分引入残差动量，之后平滑整个分数：

```text
ResidualMomentum = sum(weight[k] * Rank(sum_k(error) / std_k(error)))
MixedMomentum    = 0.5 * Momentum + 0.5 * ResidualMomentum
E30              = EMA30(0.65 * MixedMomentum
                         + 0.25 * Rank(-VolumeMean20 / VolumeMean120)
                         + 0.10 * Rank(-Volatility20))
```

对每只股票，先用同一日其他股票的平均收益作为参照。用此前 126 个观测估计截距和斜率，再从当日个股收益中扣除预测部分得到 `error`。残差的 60、120、252、20 日窗口权重与价格动量相同。残差信号不足时用价格动量替代。平滑采用 `span=30, adjust=False`，30 不是调仓间隔。

两种因子共用资格门：

```text
R60 > 0  且  Close > EMA100
```

原版按 `BehavioralScore`、路线 B 按 `E30` 从合格标的中最多选四只。参考仓位按 20 日年化波动率倒数分配，总风险资产上限 95%，单股上限 35%。路线 B 不为第五至第七名留席。账户实际目标另受预算、波动率和交易成本约束，不能按参考权重直接推算手数。

## 3. 兼容单股优化器权重

以下统计适用于原版因子。E30 不计算这组三个月回放统计，也不把兼容字段的默认值当作业绩。原版对每只股票回看最近 63 个交易日，历史模拟以 5 个交易日为一个目标持有块：

```text
入选前四：payoff = stock_return - cross_section_mean_return
未入选：  payoff = cross_section_mean_return - stock_return
```

这样衡量的是因子对该股票的排序能力，而不是市场普涨带来的裸收益。令样本数为 `n`，样本日均值为 `mean`，样本波动为 `sigma`：

```text
reliability = n / (n + 20)
posterior_mean = reliability * mean
posterior_se = max(sigma, 0.5%) / sqrt(n + 20)
p_positive = NormalCDF(posterior_mean / posterior_se)

optimizer_weight = 0.55 + 0.45 * reliability * p_positive
```

最终权重限制在 `[0.55, 1.0]`。旧单股路径用它控制服从因子目标的强度；新交易成本组合不使用此惩罚系数，但保留历史统计/接口字段。它不是目标仓位，也不是买入手数。

响应审计字段包括：

- `optimizer_weight`
- `trailing_3m_factor_return_pct`
- `trailing_3m_hit_rate`
- `trailing_3m_sample_size`
- `components.trailing_3m_p_positive`

委员会面向用户的综合结论会把行为因子放在普通技术证据之前，显示“因子分数、前四状态、目标仓位”和“近三个月因子收益、命中率、样本数、优化器权重”。Android 弹窗使用同一组字段单独展示。`optimizer_weight` 是优化器服从因子目标的强度，`target_weight_pct` 才是仓位，两者不得在 UI 中互换。

桌面主窗口和 Android 主界面会单独列出“行为因子目标前四”，并在对应标的卡片显示模型目标仓位。该区域点击后打开对应标的，固定标注“模型目标，不是持仓”；不得依据 `selected=true` 修改或描述真实账户持仓。

## 4. 收益校准与调仓

行为分数不是直接的收益百分比。系统在可用历史中每 20 个交易日抽取一次点时样本，寻找和当前分数最接近的最多 40 条后续 20 日收益，并用 20 条横截面总体先验等价样本收缩：

```text
expected_return_20d = (n * local_mean + 20 * prior_mean) / (n + 20)
```

生产目标成员和目标权重由周日任务计算，并在下一个交易日 09:30 生效，状态文件是：

```text
data/behavioral_factor_state.json
```

该文件包含关注/持仓标的派生出的**因子模型目标组合**，属于本地生成数据，必须保持 git ignored。`targets.<symbol>.selected=true` 只表示标的进入因子目标前四，不表示真实账户或委员会影子账户已经持有。真实持仓只能以 `accounts.db` 的 `real` 账户为准。状态文件和 API 评估同时通过 `selection_scope=factor_model_target_portfolio`、`represents_account_holdings=false`（单标的评估中为 `represents_account_holding=false`）明确这个边界。

冻结的是本周目标资格，不是账户持仓。`target_membership_frozen_from_...` 不能翻译成“仍持有”。`retention_rank` 只在 P7 的前七保留规则中参与席位分配；路线 B 使用严格前四。20 日校准收益可用于入场判断，但不直接进入路线 B 的仓位目标函数。

周日计算不会直接覆盖当前生效目标。它写入 `pending_target_update`，其中包含完整目标、评分时间、数据截止日和下一个 XSHG 交易日 09:30 的生效时间；监控轮次到达该时间后一次性提升为当前目标。这样周日评分与周一开盘之间不会提前交易，也不会再因为旧的五交易日锚点把生效时间推迟到下一周。旧版没有 `activation_policy` 或 `pending_target_update` 的状态仍按五交易日冻结规则兼容读取。

## 5. 调用链

```text
jobs.market_monitor_runtime.run_monitor_round
  -> jobs.market_monitor_quotes.build_behavioral_factor_context
  -> core.ashare_behavioral_factor.assess_behavioral_universe
  -> services.ashare_allocation.prepare_account_plan
  -> 路线 B: compute_cv_exposure_cap + optimize_iv_ntz_portfolio
     P7: optimize_transaction_cost_portfolio
  -> backend.server.run_committee_direct / portfolio_optimizer
  -> 组合剩余订单、提醒与账本检查
```

决策模式由 `core.decision_mode.normalize_decision_mode()` 统一归一化。空配置默认 `algorithm_only`，因此不要通过删除 LLM API key 来省钱；删除 key 只是让旧链路报错或降级，正确做法是保持默认算法模式，或在请求中传 `decision_mode="algorithm_only"`。算法模式会在响应中返回 `decision_mode=algorithm_only`，并在 `cio_memo` 写入 `[ALGORITHM_ONLY_DECISION] ... llm_calls=0`。

`core.daily_stock_selector.build_daily_selection()` 未传 `model_key`，沿用原版评分。它在新闻、板块资金和北向资金的候选池里按资格门和横截面前四过滤，综合分只在入选者中排序。监控则对持仓和关注池按主模型计算，因此日度选股不必与 E30 周目标一致。

周日 `behavioral_factor_calculation` 对完整持仓和关注池计算主模型，并在启用 P7 对照时用同一批历史另算一份旧因子，写入 `data/shadow_p7_behavioral_factor_state.json`。公开缓存 `data/behavioral_factor_assessments.json` 只列主模型前四，包含 `model`、`candidate_count` 和 `selected_count`。桌面“更新”是评分完成时间，“生效”是下一交易日 09:30。切换主模型时，若状态文件中的模型名不同且历史齐备，监控会刷新目标。

生产决策不再回退旧技术收益模型。缺少有效因子时，后端先合并目标标的、真实持仓与关注列表补建横截面；仍失败则输出 `WAIT/factor_unavailable`，桌面显示灰色卡片并禁止交易。日度选股会过滤这类候选，并在摘要写入 `factor_unavailable_filtered`。

HTTP/App 接口只新增可选 `behavioral_factor` 字段，原有字段没有删除或改名。旧客户端可以忽略它。Direct 单标的调用如果无法形成至少四只股票的有效横截面，会标记 `low_confidence=true` 并使用兼容回退，不会把单票百分位伪装成前四。

手机本地委员会返回单标的根 JSON，远程任务可能使用 `result.by_asset` 包装。APK 的纯 Kotlin/Gson 解析器同时接受两种结构，并把本轮 `entry_exit_points` 直接交给弹窗，保证行为因子接入不会导致回踩、突破、止损或止盈价格线在展示层丢失。

## 6. 无未来数据规则

- 特征、横截面排名和收益校准共用同一个 `as_of` 截点。
- 三个月权重在历史块起点确定成员，只使用之后一天的收益评价已经形成的信号。
- 任何修改必须通过 `tests/test_ashare_behavioral_factor.py` 的点时不变性测试。
- 日度选股至少读取 2 年历史；少于 252 根有效日线时明确低置信度。

## 7. 回测边界

82 个交易日研究对照（2026-03-12 至 2026-07-10，24 只本地冻结 A 股样本）中，研究版 20 日调仓行为因子得到：

| 指标 | 研究版行为因子 | 当时委员会基座 |
|------|----------------|----------------|
| 总收益 | +63.8573% | -12.9719% |
| 换手率 | 254.6893% | 5449.2038% |
| 最大回撤 | -11.0715% | -21.6536% |
| 交易数 | 17 | 351 |

这是旧版因子每 20 个交易日调仓的研究结果，不代表当前周度 E30 组合或 P7 影子账户的收益。模型差异、账户约束及对照报告口径见[第 18 章](18-transaction-cost-portfolio.md)。

研究脚本：

```powershell
uv run python scripts/compare_arxiv_factors.py --start 2026-03-12 --end 2026-07-10
uv run python scripts/compare_hybrid_factor.py --start 2026-03-12 --end 2026-07-10
```

报告写入 Git 忽略的 `reports/`。迁移时应区分主模型和 P7 的本地状态，不要把状态文件提交到公开仓库。
