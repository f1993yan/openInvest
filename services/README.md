# services/

外部服务集成（IO 边界）。所有需要"网络往外打"或"读邮件/外部 API"的代码都在这里，方便 mock 测试和限流。

## 内容

- `commsec_reader.py` — IMAP 拉 CommSec 成交回执邮件 + 解析 → 转成 trade dict（symbol/units/amount/email_id）
- `news.py` — 新闻搜索（DuckDuckGo via `ddgs` + 网页正文抽取 via `trafilatura`）；macro_strategist 用
- `notifier.py` — 邮件发送（Gmail SMTP）；daily_report 完成后给用户发 brief
- `ashare_allocation.py`：主模型选择、真实与委员会账户独立周计划、原子持久化、成交游标和余量检查。求解委托 `core.transaction_cost_portfolio`。
- `shadow_p7_tracker.py`：独立模拟 P7，记录每日权益和操作差异，生成[周期对照报告](../docs/wiki/18-transaction-cost-portfolio.md)。不写入真实或委员会账户。

## 与其他目录的关系

- 上游：`jobs/commsec_sync.py` 调 `commsec_reader.fetch_new_trades()`；`jobs/daily_report.py` 调 `notifier.send_brief()`
- 下游：原生第三方库（imaplib / smtplib / ddgs）
- 测试：`tests/test_commsec.py` mock IMAP 服务器
