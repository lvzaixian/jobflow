---
name: jobflow-m3-review
description: >-
  Audit prepared JobFlow drafts for eight concrete defects only when requested.
  Make small deterministic fixes while preserving resume STAR bullets.
---

# JobFlow M3 按需复核

在项目根目录执行 JobFlow 命令。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`（下文示例按平台替换前缀）。

先运行 `.venv/bin/python -m jobflow web ensure`。仅在用户主动要求查硬伤时启动，默认由用户在工作台自审或一键通过。复用现有材料、简历编译和审阅操作。

用 `.venv/bin/python -m jobflow m3 list-materials --review-status draft --json` 定位本批，对照岗位 JD、M1 与 PDF（可用 `pypdf` 核对页数和文本层）。1–4 份单次检查。≥5 份可按岗位分给 2–3 个并行轻量子代理，只读核对，由主助手统一修改。

## 只查八项

1. 公司、岗位或城市串台。
2. 身份、联系信息、学校或到岗与出勤口径偏离 M1。
3. 日期、奖项级别或成果与事实矛盾，或缺少来源。
4. 渠道硬格式。邮件地址及 JD `naming_rule`、必需附加件，BOSS 前 20 字含两个实证点且无寒暄、全文 60–110 字，官网必填与选项对应。
5. 简历超一页、文本乱码或残留 `[XX]` 等占位符。
6. 对外材料泄露内部 ID、本地路径或原始敏感信息。
7. 明显 AI 模板式开场。
8. 跨批次误配简历或附加件。

**严禁重写 STAR 要点。** 只修确定性硬伤，如错别字、命名、意向字段或多余开场。改动 TeX 后重新编译并校验 A4 单页，用 `m3 save-material` 保存为草稿。缺件、事实不确定或收件目标有冲突时保持 `draft`，交用户决定。

按岗位给简短改动清单与阻塞原因。只有用户明确要求时才通过已核验的材料，外发仍走 `m4 plan` 和当次确认。

核对当前简历版本与附件显示名。换版后重新审阅。发现人工线索或未决投递锁时交回人工核实，可用 `m4 list-locks` 定位。复核记录只写缺项和脱敏状态。
