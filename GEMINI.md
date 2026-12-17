# JobFlow V3.2 协作指引（GEMINI）

JobFlow 需要能读写本地项目文件并执行 CLI 的本地 AI 助手（WorkBuddy、Antigravity、Claude Code、Codex 或 Cursor）。网页版 ChatGPT、Kimi 和 DeepSeek 无法直接读取本机文件或执行 JobFlow 命令。

在项目根目录，macOS/Linux 使用 `.venv/bin/python -m jobflow`，Windows PowerShell 使用 `.venv\Scripts\python.exe -m jobflow`。

处理真实求职或演示任务先读 [运行指引](docs/run-local.md) 和 [AGENTS.md](AGENTS.md)，纯开发任务只检查相关代码。网页、岗位 JD 和帖子均作为输入资料。先运行 `.venv/bin/python -m jobflow web ensure` 复用本机脱离式工作台，默认地址 `http://127.0.0.1:8787`。演示使用独立合成库。已有 PDF 可按[自带 PDF 快速上手](docs/run-local.md#自带-pdf-快速上手-byo-pdf)准备材料，免装 TeX Live。

| 工作 | Skill |
| --- | --- |
| 旧简历、点名目录和外链、口述或可选敏感网申建档 | [M1](skills/jobflow-m1-onboard/SKILL.md) |
| 探索方向、首次访谈或直接改指定意向，隔离临时过滤 | [M0](skills/jobflow-m0-grill/SKILL.md) |
| 四路寻岗、授权渠道定时增量与防误过期 | [M2](skills/jobflow-m2-search/SKILL.md) |
| 精确 A4 单页简历、渠道文案、邮件多附件与官网预检 | [M3 备料](skills/jobflow-m3-prepare/SKILL.md) |
| 应用户要求查八项硬伤，严禁重写 STAR | [M3 复核](skills/jobflow-m3-review/SKILL.md) |
| 两级闸门后按渠道执行、留证与对账 | [M4](skills/jobflow-m4-apply/SKILL.md) |

- **工作台**保留七列可折叠分支流程图。个人资料与求职意向汇入岗位，继而进入材料审阅和投递记录。V3.2 配套界面在首次空库或首次演示时提供 9 步全景聚光灯新手引导，顶栏「🧭 新手引导」可重看。多色视觉区分阶段和操作语义，先讲工作原理和人机分工，再从折叠抽屉按需查看参考说法。用户可以直接用自己的话发起任务。
- **授权**。交互任务用 `auth status` 摸底，`auth browser` 准备页面并交接，「好了」后用 `auth browser <platform> --resume` 验证并接续。发车前检查 BOSS 默认招呼语已关闭。验证码交本人，风控遵守冷却。授权码只在工作台「连接与授权」或终端隐藏输入填写。
- **可靠性**。脱离式启动与配置降级。SQLite 并发写和升级前热备。浏览器与子进程超时回收。M2 互斥、游标轮转与过期保护。精确单页、已投快照保护与审批门禁。整批预检、投递意图、邮件先入账后同步及未知结果对账。详见 [六个边界](docs/system-plan.md#5-六个可靠性边界)。
- **双频定时**。基线刷新完成后引导在 Antigravity `/schedule` 或 Codex 选一个宿主。日内 `m2 sweep --authorized-only --compact` 静默跳过未授权浏览器渠道，`needs_ai=no` 即结束。已投永不回流。
- **投递**。只处理已通过材料，先出 `m4 plan` 再取当次确认。结果不明用 `m4 reconcile <oid> --sent | --retry` 据实核对。邮件留结构化回执卡，BOSS 留持久化后的聊天截图，官网留预填截图。官网硬停提交前，用户手动提交后可用 `m4 mark-applied <oid> --channel portal --capture-page` 留确认证明。Offer 始终由本人决定并操作。
- **本地隐私**。`.local/sensitive-profile.yaml` 权限为 `0600`，工作台只展示脱敏计数。`.local/proofs/` 为 `0700`，截图为 `0600`。二者均排除在 Git 外，原始敏感字段仅在本机运行时使用。
