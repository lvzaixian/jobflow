---
name: jobflow-m1-onboard
description: >-
  Bootstrap or update JobFlow M1 from a resume, selected folders or links,
  a short conversation, or an optional local sensitive ATS profile.
---

# JobFlow M1 个人资料建档

在项目根目录执行 JobFlow 命令。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`（下文示例按平台替换前缀）。

先运行 `.venv/bin/python -m jobflow web ensure`，完成后在工作台「个人资料」核对。四条入口均可单独使用，按用户已有的材料起步，适用于理工、人文、商科和设计学生。

1. **只有一份旧简历**。PDF、Word、图片或文本均可先搭骨架。剔除 OCR 噪声，疑点标待核实，允许缺项后补，避免催补或把补材料作为建档前提。
2. **指定本机目录或线上链接**。为明确点名的目录和 GitHub、Notion、Figma 等链接建「摘要 + 可回查索引目录」，登记路径或 URL、标题、本人角色及出处，原件留在原处。跳过指向范围外的软链，访问受限标待核实。获公开展示授权的链接才进入投递材料，用户选定的邮件附件按需放入 `.local/m1/`。
3. **没有现成文档**。用轻量口述问答了解在读情况、可到岗时间、做过的事和本人贡献，逐项确认已知事实，空白允许以后补。
4. **可选敏感网申资料**。按需用 `.local/sensitive-profile.yaml` 的 `identity`、`contact`、`emergency_contact`、`portal_defaults` 四块保存用户授权的字段，原子写入并检查权限为 `0600`（`chmod 600`），确认 Git 忽略。偏好离线编辑时提供 `config/sensitive-profile.example.yaml` 供本地填写。工作台只显示脱敏计数。

**保密硬规则**。严禁在聊天回复中回显原始证件号、完整住址或敏感凭据。敏感原值也不得进入日志、简历、SQLite、演示库或 Git。

用 Markdown 分节和「字段：值」格式把学历、学校、毕业年份、到岗与出勤、技能和作品索引写入 `.local/profile.md`，在 `.local/m1/` 按经历记录时间、角色、本人动作、真实产出与出处。增量只改对应条目。交付时汇报就绪与待核实项，配置意向时转入 `jobflow-m0-grill`。

**原件处理**。Word 文本框可用 `zipfile` 从 `word/document.xml` 提取全部 `w:t`（含 `w:txbxContent`），或请本人导出 PDF。飞书等受限链接先用宿主已有授权读取，再请本人导出 Markdown/PDF 或粘贴正文。仍不可读就登记标题、两句口述事实和原链接，标待核实。HEIC/HEIF 照片请导出 JPG 或 PNG。超过 10 MiB 的附件请准备压缩版或可访问链接。附件及分享凭据逐岗位授权，凭据不进入通用索引。
