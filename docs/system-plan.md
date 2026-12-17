# JobFlow V3.2 系统架构与实施规格

V3 保留单一 Python 包、六表 SQLite 本地库与四路寻岗，配套六项轻量技能、脱离式工作台、聚光灯漫游和三路投递证明。本文描述 V3.2 契约，当前检出版本的命令兼容性见 [运行指引](run-local.md)。旧规格见 [归档](archive/)。

## 1. 设计总原则

1. **自动化 > 所谓“智能”**：把 AI 精力集中在最有价值的 M2 语义初筛和 M3 按岗定制材料，不再堆砌易碎的消息抓取或低频分析面板。
2. **Agent 即后端引擎，看板即审阅视图**：Codex 与 Antigravity 通过 `skills/` 与平铺 CLI 驱动全流程；本地看板固定监听 `http://127.0.0.1:8787`，免跳转直开，仅做同源 CSRF 防护。
3. **单一事实库与硬不变量**：真实岗位和投递状态集中在 `.local/jobflow.db`；凡标记为 `status = 'applied'` 的岗位，后续任意一轮 M2 更新、跨渠道去重或过期扫描均不得重置其状态，永久隔离在「已投」。
4. **审阅全部聚合在看板，发车走两级人工确认闸门**：全部渠道（邮件 / BOSS / 官网）在一屏内集中看高清简历并改稿通过，发车前打印最终核对表经用户确认后再按渠道风险分级执行。

---

## 2. 六表统一数据模型（`.local/jobflow.db`）

1. **`opportunities`**：岗位主表（归一公司/标题/城市/薪资/完整 JD、轨道、语义评分、唯一生命周期 `status IN ('candidate','queued','applied','ignored','expired')`、`is_starred`、`missing_streak`）。
2. **`sources`**：一岗多源表（`channel`、`channel_priority`、`source_external_id`、`requisition_id`、`source_url`、`clean_full_jd`、`raw_jd`、`apply_method`、`apply_target`、`naming_rule`、`raw_evidence_json`、`source_status`）。
3. **`materials`**：M3 材料包表（`opportunity_id UNIQUE`、`channel_type IN ('email','boss','portal')`、`resume_pdf_path`、`resume_png_path`、`resume_bundle_dir`、`email_to/subject/body/attachment_name`、`greeting_text`、`portal_url`、`portal_schema_json`、`portal_answers_json`、`extra_attachments_json`（默认 `[]`）、`review_status IN ('draft','approved')`）。
4. **`applications`**：M4 已投台账表（`opportunity_id UNIQUE`、`applied_channel`、`applied_at`、`resume_snapshot_path`、`content_snapshot_json`、`stage_note`、`external_receipt`、`proofs_json`（默认 `[]`））。
5. **`crawl_runs`**：M2 运行日志表（`channel`、`m0_search_hash`、`status`、`fetched_count`、`new_count`、`updated_count`、`expired_count`、`pages_checked`、`stop_reason`、`error_summary`）。
6. **`meta`**：轻量键值表（`schema_version`、`last_full_m0_hash`、`last_full_run_at`、`adoption_history_json`、`auto_pipeline_hint_dismissed`、写前意图 `delivery.inflight:<oid>`、BOSS 未知锁 `boss.delivery_unknown:<oid>`、官网暂存证明 `portal.prefill_proof:<oid>`）。

---

## 3. 工作台与只读接口

顶部保留七列可折叠的横向分支流程图。左侧上下排列两个独立页面「个人资料」和「求职意向」，动画 SVG 曲线汇入「岗位」。「岗位」接到「材料与审阅」，再接到「投递与记录」。另有一条虚线弧从「个人资料」直接连到「材料与审阅」。折叠后变为单行顶栏，折叠偏好保存在 `localStorage`，桌面宽度留给岗位列表、常驻 JD 阅读和并排的简历与文案审阅。

两页分别使用只读 API `GET /api/profile` 和 `GET /api/intent`。M1 就绪状态根据实际资料检查，M0 搜索哈希用于判断寻岗条件是否变化。`--demo` 为两页提供隔离的合成数据，整个演示模式只使用合成数据和独立演示库，读取范围排除真实个人文件。

「个人资料」和「求职意向」都采用平铺双栏。左栏分别呈现轻量 SVG「个人资料脉络图」与项目、经历索引卡，或求职意向概览卡。右栏常驻「持续扩充」或「随时调整」协作面板，提供自然语言提示模板。理工、人文、商科和设计等背景均可采用轻量索引加外部链接的方式整理资料。 所有卡片均直接展开，移除折叠三角控件。

「岗位」通过顶部的「发现岗位 / 查看想投」分段切换共用列表与常驻 JD 阅读区。筛选器下方、岗位卡上方的列表操作栏随视图显示「全部标为想投」或「一键准备材料」。右侧「更新与定时」打开引导弹层，可立即刷新，或在 Antigravity 用 `/schedule`、在 Codex 用定时任务设置周期更新。岗位详情展示清理后的 JD，已移除顶部黄色找岗指令横幅、详情里的「查看采集原文」和各平台跳转按钮。SQLite 保留 `sources.source_url` 与 `sources.raw_jd`，供 M3/M4 自动化和审计使用。 岗位卡支持整卡点击和 ↑/↓ 切换，来源平台与投递方式分别显示。

「材料与审阅」使用全宽布局，并排展示简历和可编辑文案，空状态隐藏发车栏。「投递与记录」的空状态说明两次确认：先通过材料审阅，再核对批次清单并明确确认。官网按 `fill_and_pause` 上传简历并补填表单，停在提交前由本人核对并提交。工作台使用自然语言提示预览卡，按钮统一为「复制发给助手」。

9 步全景聚光灯漫游介绍工作流和人机分工，并带用户查看资料、岗位、「材料与审阅」及投递记录。全新空库或首次演示自动一次，有业务记录的正式库从「🧭 新手引导」主动打开。离开时恢复原页面与折叠状态。前端用原生 SVG 圆角遮罩与停靠提示卡，遵守严格 CSP。演示使用合成证明和独立数据库。

自带 PDF（BYO-PDF）允许把已有单页 PDF 登记到岗位材料，在「材料与审阅」预览并通过相同的审阅闸门。用模板定制时仍可生成精确 A4 单页 PDF 与 300dpi PNG。

生命周期命令为 `web start|stop|status|open|ensure`，安装入口为 `python3 bootstrap.py --init --start`。工作台只读显示敏感库配置计数。

### 主动授权与接管

- `.venv/bin/python -m jobflow auth status [--live] [--json]` 汇总 `ego-browser`、BOSS直聘、小红书、实习僧、官网会话、发件邮箱连通状态和自动预填信息。
- `.venv/bin/python -m jobflow auth browser <boss|xhs|shixiseng|portal|all> [--portal-url URL]` 由 Agent 准备准确的登录页并 `handOff()`，交给本人 1–3 步扫码或验证码操作。本人回复「好了」后，`.venv/bin/python -m jobflow auth browser <platform> --resume` 执行 `takeOverTaskSpace()`、实测 DOM 登录态，核验通过后解除 `auth_expired` 冷却。BOSS 接管还会核查并关闭「默认自动打招呼语」。Agent 随即续跑中断的 M2 扫岗、M3 预检或 M4 投递。`paused_risk` 与验证码须人工处理并遵守冷却。
- 发件邮箱缺凭据时，`.venv/bin/python -m jobflow auth mail --open-guide` 用 `ego-browser` 打开 163/126/QQ 网页邮箱。工作台顶栏「连接与授权」预填姓名、邮箱、服务商，本人只粘贴 16 位授权码并点击「测试连接并保存」，也可用 `.venv/bin/python -m jobflow auth mail` 隐藏输入。授权码只在本地入口填写。后端以 `0600` 权限原子保存 `.local/mail.env`，并验证真实 SMTP + IMAP（含 163/126 RFC 2971 `ID` 握手）。验证通过后 Agent 续跑待处理邮件。自动发送沿用两级人工闸门，底层字段见 [常用口令与定时任务](prompts-and-schedule.md)。

## 4. 五大模块闭环规格

### M0：求职意向与工作流配置（`jobflow/m0.py`）

- 配置文件：`.local/m0-intent.yaml`（支持从旧版 `.local/m2/profile.yaml` 无缝兼容迁移）。
- `m0_search_hash` 仅覆盖 `collect + rules + semantic + target_tracks`，严格排除 `workflow` 策略开关，确保切换自动备料或投递模式不会误报重跑 M2。
- `effective_keywords("en")` 严格只返回英文词表，防止中文关键词污染 Workday 等外企英文站。

### M1：个人资料库（纯文件目录）

- `.local/profile.md`（结构化个人基础字段，兼供 M4 官网填表）、`.local/m1/`（经历底稿）、`resume/content.tex` 与 `resume/证件照.jpg`。

- `.local/sensitive-profile.yaml` 使用 `0600` 并受 Git 忽略规则保护。结构为 `identity`、`contact`、`emergency_contact`、`portal_defaults`，网申运行期解析 `{{sensitive.*}}`，严禁原值进入 SQLite、日志或回复。模板为 `config/sensitive-profile.example.yaml`。

### M2：四路充分寻岗与周期更新（`jobflow/collectors/` + `jobflow/lifecycle.py`）

所有浏览器渠道共用一次安装并登录的 `ego-browser`（`ego-lite`），复用同一浏览器会话。采集保障由 JobFlow 自身提供，`jobflow/safety.py` 管理每日配额、冷却和游标，`jobflow/scripts/_shared.mjs` 在列表阶段预筛并支持从检查点恢复，`boss_send.mjs` 加强发送结果核验。遇登录墙时按主动授权流程接管后从检查点续扫，遇验证码时暂停对应渠道并交本人处理。

- **公司官网**采用 `httpx` 连接池，最多并发采集 6 个主机。飞书 ATS 与直连接口按城市筛选，Workday 使用英文关键词。探活按来源缓存 48 小时，缓存到期后才复查，最多并发验证 8 个主机；延迟官网由 `ego-lite` 补采。
- **BOSS直聘**扫描推荐流和最新搜索。
- **小红书**扫描 `/explore` 自然推荐流和最新搜索，跳过已知帖子并按正文完整度决定是否读取海报。
- **实习僧**通过 `m2 shixiseng` 扫描 `shixiseng.com` 的搜索和推荐流。

- **高频低 Token 轻扫**使用 `.venv/bin/python -m jobflow m2 sweep --authorized-only --compact`，先扫一页自然推荐流，再按游标轮转最新查询，整页已知早停。定时任务读到 `needs_ai=no` 即结束。
- **全量刷新**使用 `.venv/bin/python -m jobflow m2 refresh`，官网 HTTP 与浏览器渠道并行，含来源 48 小时 TTL 探活和延迟官网补采。基线完成后在一个宿主配置双频任务，定时全量加 `--authorized-only`，静默跳过未授权渠道。

普通 JD 由 `jobflow/jd_format.py` 无损换行。小红书正文完整时跳过海报 OCR，正文与海报重叠达到 78% 时按规则去重，中等改写重叠可在同一次 `apply-eval` 中提交 `merged_jd`。小红书 JD 使用确定性的 `clean_xhs_jd()` 清理 `[图片文字N]`、`【海报...】` 和「未注明」等 OCR 噪声，去掉重复与模板块，把独有薪资、邮箱和岗位要求融入可读正文。历史库已通过 `db clean-jds` 回填，原文保留在 `sources.raw_jd`。

### M3：定制材料引擎与一屏集中审阅（`jobflow/m3/` + `jobflow/web/`）

- `resume_bridge.py` 直连 `resume/scripts/run.py`，接收 Agent 基于 `resume/template.tex` 撰写的完整 `content.tex`（保留 `\ResumeHeader`、`\ResumePhoto`、`\ResumeIntent`、`\ResumeEntry`），校验精确 A4 单页 PDF + 300dpi PNG，输出可读目录 `resume/outputs/YYYY-MM-DD_公司_岗位_vNNN/` 并自动清理 `.build/runs/`。
- `portal_inspect.mjs` 在备料前只读预检官网表单字段、下拉选项、开放式问答题与附件槽，生成 `portal_schema_json`。如需登录，Agent 走官网授权流程并续检同一表单。
- 「材料与审阅」同屏呈现高清可缩放简历与按投递方式定制的可编辑卡片，`⌘↵` 通过并跳转下一岗。

- `m3 build-resume --replace-latest` 复用同日未引用的输出版本。已投快照路径存在引用时创建新版本。
- `extra_attachments_json` 保存邮件附加件的合规本地文件或缺件状态。白名单文件解析后须位于 `.local/m1/`，与简历合计 ≤10 MB，禁止压缩包和配置凭据。超限或在线资产用正文链接，缺件留草稿。工作台展示附件清单、缺件提醒及 BOSS 前 20 字。
- 官网预检等待 SPA 水合并使用 `load_m1_rich_profile()` 映射可核实的扩展资料。审阅支持逐份、批量通过及用户触发的八项缺陷复核。

### M4：三路分级自动化投递（`jobflow/delivery/` + `jobflow/scripts/`）

- **仅邮件**（`email_delivery.py`）：标准 `smtplib.SMTP_SSL` 直发（`auto_send`）+ `imaplib.IMAP4_SSL`（含网易 163/126 RFC 2971 `ID` 握手）或 Gmail CLI 存草稿箱（`draft_only`，开源默认）；强制邮箱正则校验防 OCR 错字。
- **BOSS 等招软**（`boss_delivery.py` + `boss_send.mjs`）：支持 `auto_send` 与 `prefill_only`（开源默认），内置 4 道硬护栏（接管后核查并关闭默认自动打招呼语、校验「立即沟通」跳过「继续沟通」、8–15s 停留 + 45–120s 随机间隔 + 每日上限、遇验证码立刻 `handOff()`）。
- **公司官网网申**（`portal_delivery.py` + `portal_fill.mjs`）：默认 `fill_and_pause` —— 先上传定制简历触发 ATS 自动解析，再补填未解析字段与 M3 开放题答案，保留标签页停在「提交」按钮前供用户 5 秒核对并点击提交。遇登录墙时接管后续填到同一提交前状态。


三路证明在「投递与记录」查看。邮件结构化回执仅存 `applications.proofs_json`，包括 Message-ID、附件名、体积、SHA-256、同步后可得的 IMAP 文件夹名和 APPENDUID。BOSS 消息持久核实后截图。官网停页截图先暂存，用户手动提交后 `m4 mark-applied <oid> --channel portal --capture-page` 可补确认页并入账。截图在 `.local/proofs/`（目录 `0700`、图片 `0600`、Git 忽略），文件服务按证明 ID 寻址、限定图片及路径并禁缓存。截图失败不撤销已证实的提交或发送。

六项技能入口见 [README](../README.md#跟助手这样说)。M1、M0 分别管理事实与搜索意向，M2 产出候选岗位，M3 准备草稿、按需复核，M4 仅执行已审且经当次确认的批次。Offer 由本人操作。

## 5. 六个可靠性边界

| 边界 | V3 不变量 |
| --- | --- |
| 本地服务 | 脱离式本机守护以健康接口核验进程，意向损坏时降级并展示错误，授权网络 I/O 在写锁外。 |
| SQLite | `busy_timeout=15000`，WAL 与 `BEGIN IMMEDIATE` 有界重试，读路径零业务写。v2→v3 在线热备，迁移事务内新增两个 JSON 列并更新 schema 元数据，仍为六张表。配置和运行状态文件原子写。 |
| 浏览器与子进程 | 进程组看门狗和单步超时，浏览器采集轻扫预算 90 秒、全量单次上限 600 秒。失败保留脱敏错误与可用检查点，无人值守保持焦点。 |
| 寻岗与探活 | OS 非阻塞 `m2.lock` 随进程退出释放。争用输出 `already_running` 与 `needs_ai=no`，从游标接续增量。登录渠道未探活时受保护，异常零记录和休眠后的单轮缺失不触发老化，至少五个主机中逾 80% 异常时熔断。已投永不回流。 |
| 编译与审阅 | 编译有硬超时及跨平台锁，统一仓库路径，保留已投快照。单份审批、批量审批、API 更新和投递预检共用完整性校验，缺少简历、必需附加件、有效目标或必要文案的项留待修复。 |
| 投递与对账 | 对确认批次先整批预检并写前记录发送意图。SMTP `250 OK` 先记已投再同步 IMAP。BOSS 按原始来源名称核验并做持久检查点。官网允许合法 HTTPS ATS 跳转并逐项记录进度，硬停在提交前。结果不明时加锁，据实用 `m4 reconcile <oid> --sent` 或 `--retry` 收口，重试前重新核对批次。 |
