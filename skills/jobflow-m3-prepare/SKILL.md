---
name: jobflow-m3-prepare
description: >-
  Prepare JobFlow drafts from verified M1 facts and queued job descriptions.
  Build tailored one-page resumes, BOSS greetings, email attachments and portal answers.
---

# JobFlow M3 定制材料

在项目根目录执行 JobFlow 命令。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`（下文示例按平台替换前缀）。

先运行 `.venv/bin/python -m jobflow web ensure`。用 `.venv/bin/python -m jobflow m3 list-queued --json` 定位想投岗位，点名重做才加 `--include-existing`。逐岗核对 JD、渠道、`.local/profile.md`、相关 `.local/m1/` 记录与 `resume/content.tex`。M2 开启 `auto_pipeline` 时可按上限接续。

**先试做 1–2 岗**。按用户选定的想投岗位备料，先把这批草稿交回工作台看效果。只有一份简历也可用已核实事实试做，逐岗说明已成稿的简历和渠道文案，以及可后续补证的经历、待确认字段或缺件。

按 `delivery_eligibility` 核对路线。微信、私信、只有内推码或仅实习僧站内入口的岗位交回人工处理，提供原帖位置及操作提示。已有批准材料同样重新核对来源。

## 官网材料先预检

运行 `.venv/bin/python -m jobflow m3 inspect-portal <oid>`，等待 SPA 水合后只读核对必填、选项、附件槽和开放题。遇登录墙按 [授权流程](../../docs/run-local.md#连接与授权) 接管同页后续检。

用 `load_m1_rich_profile()` 对应作品、竞赛、证书、社交账号和项目角色等字段，开放题只用已核实经历。保留 `portal_url`、`portal_schema_json` 和 `portal_answers_json`。先用 `auth status --json` 核对固定模板键的就绪状态。当前宿主只提供计数时，留给本人停页填写。严禁打开敏感 YAML 原文或回显原值。仅对已填且明确对应的字段写 `{{sensitive.identity.id_number}}` 等占位符，仅供 M4 运行期解析，严禁原值入 SQLite。缺必填或事实不足时留空并在 `notes` 标出。

## 五层零编造简历定制

1. 拆 JD 硬技能、核心职责、业务语境与资格门槛。
2. 用真实交付物说明转岗能力。人文写研究或编辑产出，金融写口径与分析，设计写原型及迭代，硬件写测试与约束。跨专业说明可迁移技能和实际学习进度。零实习可用课设、竞赛、社团或志愿项目，明确经历性质与本人分工。
3. 按实际分工用精准动作替换「负责／参与」，把可核实结果放在前面。
4. 按证据阶梯选材。业务指标 → 效率变化 → 执行规模 → 可验证交付物。缺数字就降到下一阶，严禁编造数字或成果。
5. 重排已修课程与已掌握技能，删掉模板黑话「赋能／抓手／闭环／矩阵／全链路／深度参与／显著提升」。

星标或高匹配岗回到 M1 深度打磨。同赛道常规岗复用合适底稿，核对意向、前两条要点和关键词。

按 JD 语言出稿。英文 JD 用英文简历和邮件，无照片时用满宽版式，意向写 `Target Role:`。中文 JD 用中文。

已有定稿 PDF 优先走 `m3 attach-resume <oid> --pdf <file.pdf>`，无需 TeX 或 Poppler。LaTeX 方案基于 `resume/template.tex` 保留 `\ResumeHeader`、`\ResumePhoto`（有证件照时）、`\ResumeIntent`、`\ResumeEntry`、`\ResumeProjectGap`。将 TeX 写到受保护的临时文件后编译。

```text
.venv/bin/python -m jobflow m3 build-resume <oid> --tex <file.tex> --asset resume/证件照.jpg --replace-latest
```

无照片时省略对应照片参数。每次生成新版本，绑定新简历后回到草稿重新审阅。百分比写成 `\%`。验收精确 A4 单页 PDF 与 300dpi PNG，超页则精简后重编，归档到 `resume/outputs/YYYY-MM-DD_公司_岗位[_oid6]_vNNN/`。

## BOSS 招呼语

`greeting_text` 共 60–110 字，前 20 字必须放两个最对口的真实证明点。按背景选对口实习、作品成果、专业技能或明确出勤。前 20 字严禁「您好／请问／在吗／对贵司很感兴趣」等寒暄。后续自然交代岗位匹配、到岗与出勤。有简历备好时可写「定制简历已备好，方便发您看下吗？」。严禁虚称「简历已发」。跨专业或零实习可用「[已核实的课设交付物]，[可迁移能力]，可到岗 [已确认时长]」组织开场。

## 邮件正文与动态附件

核对 `email_to` 与 JD，排除 OCR 空格及中文符号。主题和附件名逐字遵从 `naming_rule`。正文 120–220 字，三段依次写身份与应聘岗位、匹配证据与出勤、附件或链接和落款，删掉 AI 套话。

检查 JD 要求的作品集、案例报告、GitHub、成绩单等，按三路处理。

- **本地附加件**。主简历与附加件合计 ≤10 MB。附加文件必须是解析后仍在 `.local/m1/` 的常规文件，后缀限 `.pdf`、`.png`、`.jpg`、`.jpeg`、`.docx`、`.pptx`。按显示名和路径登记在 `extra_attachments_json`，标 `status="attached"`。禁止压缩包（含 `.zip`、`.rar`）、`.local/mail.env`、配置和凭据。
- **超限或在线资产**。正文列可访问链接。访问密码只在本人明确授权的当次私密材料流程中处理。无可用链接时按缺件处理。
- **缺件**。在 `extra_attachments_json` 标 `status="missing"`，写明所需材料，供工作台显示「⚠️ 缺件提醒」。

用 `.venv/bin/python -m jobflow m3 save-material <oid> --input <bundle.json>` 保存为 `draft`。汇报各渠道备料数和阻塞项，交回「材料与审阅」。用户明确要求才转入 `jobflow-m3-review`。
