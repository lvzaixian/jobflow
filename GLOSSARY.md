# JobFlow V3.2 术语表

| 术语 | 含义 |
| --- | --- |
| **M0（求职意向配置）** | 位于 `.local/m0-intent.yaml` 的单一配置文件，定义四路采集参数、本地硬筛规则、5 项精简语义切片与 `workflow` 自动化流转策略。 |
| **`m0_search_hash`** | 对 M0 中 `collect + rules + semantic + target_tracks` 计算的 16 位 SHA-256 哈希（严格排除 `workflow` 开关）。当哈希变化时，看板顶部提示重跑 M2。 |
| **M1（个人资料库）** | 位于 `.local/profile.md`、`.local/m1/`、`resume/content.tex` 与 `resume/证件照.jpg` 的纯文件个人资料库，为 M3 提供真实证据与排版母版。 |
| **M2（全域寻岗与周期更新）** | 由 `jobflow-m2-search` 驱动的四路增量寻岗（公司官网、BOSS直聘、小红书、实习僧）、去重归一、语义初筛、过期清理与已投永久隔离流程。 |
| **M3（自动化材料准备）** | 由 `jobflow-m3-prepare` 驱动的按渠道备料：直连 `resume/scripts/run.py` 编译单页含照片 PDF/PNG、生成邮件/BOSS 招呼语、并用 `ego-lite` 预检官网需填字段生成答案对照表。 |
| **M4（三路自动化投递）** | 由 `jobflow-m4-apply` 驱动的三路交付：仅邮件（SMTP/IMAP/Gmail）、BOSS（`ego-lite` 拟人低频发送或预填）、公司官网（上传简历触发 ATS 解析 + 填表 + 留页停在提交前）。 |
| **单一本地库（`jobflow.db`）** | 位于 `.local/jobflow.db` 的 SQLite WAL 单库，仅含 6 张表：`opportunities`、`sources`、`materials`、`applications`、`crawl_runs`、`meta`。 |
| **岗位生命周期（`status`）** | 唯一状态枚举：`candidate`（活跃候选）\| `queued`（想投）\| `applied`（已投，硬隔离永不回流）\| `ignored`（已忽略）\| `expired`（已过期）。 |
| **渐进信任双模式（`m3_trigger`）** | `manual_select`（默认，先在看板挑岗或全选再备料）与 `auto_pipeline`（高信任后 M2 结束自动将新增高匹配岗送入 M3，受 `auto_prepare_cap` 限流）。 |
| **一屏集中审阅** | 看板「材料与审阅」Tab：左侧待审队列、右侧同屏展示高清可缩放定制简历与三类渠道专属编辑卡，支持 `⌘↵` 一键通过并跳下一岗。 |
| **两级人工确认闸门** | 第一闸门：材料在看板标记 `review_status = 'approved'`；第二闸门：执行 `m4 plan` 展示待发核对表并经用户当次明确确认后，才传入 `--confirm` 执行外发。 |
| **`ego-lite`（`ego-browser`）** | 复用用户真实登录态的 Chromium 浏览器 CLI，统一用于 BOSS直聘、小红书、实习僧及延迟官网的浏览器操作。 |
| **轻扫 / 全量刷新** | `m2 sweep --compact` 增量扫三个浏览器平台，`needs_ai=no` 时定时任务直接结束。 `m2 refresh` 并行采集官网和浏览器渠道，并做来源级 48 小时 TTL 探活清理与延迟官网补采。 |
| **无损 JD 整理** | `jd_format.py` 用换行整理内容，原文保存在 `sources.raw_jd`。小红书正文完整则跳过海报 OCR，重叠达到 78% 时按规则去重，中等改写重叠可在同一次 `apply-eval` 提交 `merged_jd`。 `db clean-jds` 修复孤立来源并回填格式化 JD。 |
| **来源平台 / 投递方式** | 来源为小红书、BOSS直聘、实习僧或公司官网，投递方式为邮箱直投、BOSS沟通或官网网申。工作台分别显示，内部编号和原始渠道 ID 用于开发。 |
| **工作台** | 顶部为可折叠的七列流程图，「岗位」保留列表和常驻 JD 阅读区，「材料与审阅」并排展示简历和文案。 |
| **🧭 新手引导** | 首次空库或首次演示开启 9 步全景聚光灯漫游，顶栏可随时重看。 |
| **自带 PDF（BYO-PDF）** | 用已有单页 PDF 准备岗位材料，在「材料与审阅」预览，免装 TeX Live 与 Poppler。 |
