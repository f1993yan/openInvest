# tests/

pytest 测试套件。`conftest.py` 把仓库根加进 `sys.path`，无需安装即可 `import core/jobs/scripts`。

## 内容

- `conftest.py` — pytest 配置（仅加 sys.path）
- `test_memory_store.py` — 数据完整性核心：atomic write / transaction RMW / 50 线程并发不丢更新
- `test_schemas.py` — Pydantic v2 schema 校验（v2 含 cash dict + holdings list + Holding 枚举）
- `test_web_api.py` — FastAPI 全端点 TestClient 跑通（GET 读、POST 写、DELETE，schema rollback 验证）
- `test_committee_parser.py` — 委员会 LLM 输出解析（verdict / confidence 提取）
- `test_event_store.py` / `test_event_watch.py` — 事件溯源在线迁移、宏观常驻查询和触发链路
- `test_sqlite_lifecycle.py` — WAL checkpoint/truncate 与未提交事务回滚
- `test_monitor_window_tray.py` — APK launcher 图标选择、托盘线程命令队列、隐藏/恢复/退出行为
- `test_transaction_cost_portfolio.py`：P7 求解、联合预算、前七保留、出榜清仓、点时数据、成交去重、T+1 和后端计划校验。
- `test_route_b_and_shadow_p7.py`：E30 截点与资格门、CV 缩放、IV_NTZ 预算、科创板和零股、港股取价、切换计划、P7 影子对照及弹窗。
- `test_behavioral_factor_calculation.py`：周日主模型和 P7 分开调度，公开缓存只列主模型入选者。
- `test_commsec.py` — CommSec 邮件解析（mock IMAP）
- `test_gold_price.py` — 金价快照 + DB 兜底逻辑
- `test_pnl_snapshot.py` — PnL 计算 + SVG 渲染

## 跑法

```bash
uv run pytest                    # 全量
uv run pytest tests/test_xxx.py  # 单文件
uv run pytest -v -k "concurrent" # 关键词过滤
```

## 与其他目录的关系

- 测真实代码：`core/` `connectors/` `jobs/` `utils/`
- 不测 `services/` 的网络打外（用 mock）
