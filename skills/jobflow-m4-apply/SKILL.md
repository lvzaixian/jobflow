---
name: jobflow-m4-apply
description: >-
  Deliver approved JobFlow applications by email, BOSS or official portal after
  batch confirmation. Verify proofs and reconcile ambiguous delivery outcomes.
---

# JobFlow M4 投递与对账

在项目根目录执行 JobFlow 命令。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`（下文示例按平台替换前缀）。

先运行 `.venv/bin/python -m jobflow web ensure`。连接状态和交接按 [运行指引](../../docs/run-local.md#连接与授权) 处理。「好了」只确认登录或授权完成。Offer 的接受或拒绝始终由本人决定并操作。

## 两道闸门与整批预检

1. 只处理 `review_status = 'approved'` 的材料。草稿或缺件退回「材料与审阅」。
2. 先执行 `.venv/bin/python -m jobflow m4 plan`，展示公司、岗位、渠道、目标邮箱或 URL、邮箱格式校验、模式和全部附件名与体积。逐岗对照 JD 命名、主简历与附加件配对及总大小。固定本批岗位 ID，获当次明确确认才执行。改目标、附件、名单或模式时重新列单确认。

发送邮件或打开投递页前，按来源资格剔除私信、微信、内推码及实习僧站内等人工线索，历史批准也需复核。本人完成并核实人工投递后，使用 `m4 mark-applied` 按真实渠道补记。有投递锁时先走对账。预检整个确认批次的材料完整性、合法目标、附件是否存在可读且合规、凭据和渠道冷却。失败时停批、说明具体岗位和问题，修复后重新核对清单。仅做草稿或预填也按清单处理已审材料。

## 三路执行与证明

- **邮件**。按 `workflow.delivery` 运行 `m4 apply-email --mode auto_send --confirm --ids <oids>`，或用默认 `draft_only` 存 IMAP 草稿（163/126 RFC 2971 `ID`），Gmail 可用 `--provider gmail`。缺授权码按本地授权流程补齐。记录写前发送意图。可确认的连接阶段瞬态错误最多重试一次，SMTP `535` 停批。SMTP `250 OK` 后先记已投再同步 IMAP，后续同步失败保留已投。结构化证明卡经 `applications.proofs_json` 展示 Message-ID、IMAP 文件夹与 APPENDUID（如有）及全部附件名、体积和 SHA-256。
- **BOSS**。接管先核查并关闭默认自动打招呼语。按设置用 `m4 apply-boss --mode auto_send --confirm --ids <oids>` 或默认 `prefill_only`。按原始 BOSS 来源核验岗位身份，仅「立即沟通」可发，「继续沟通」跳过发送并核对记录。停留 8–15 秒、两岗间隔 45–120 秒、受每日上限约束。遇风控或验证码立即 `handOff()` 并遵守冷却。逐条持久化检查点，核实消息持久存在后留聊天截图。仅预填时留页由本人发，确认结果后再记已投。
- **官网**。运行 `m4 apply-portal --ids <oids>`，固定 `fill_and_pause`。停页截图表示已预填。本人手动提交并确认结果后用 `m4 mark-applied <oid> --channel portal` 记录，可加 `--capture-page` 留提交确认页截图。截图失败单独说明，保留已经核实的投递状态。

## 官网填报六条原则

1. 在 `ego-lite` 等动态表单加载。上传按要求命名的单页 PDF，有「解析并覆盖」时点击，等解析稳定后修学校、专业、日期等错位，补齐空白项目角色与链接。
2. 若 `collapsed_sections_available` 报告作品、竞赛、证书或社交账号且 M1 有对口真材，在同一标签页用 1–2 轮点「+ 添加」并核验。动态下拉回读结果，仍未落值就交接。
3. 本地敏感资料仅在运行期解析 `{{sensitive.*}}`，严禁在聊天、日志或 SQLite 回显原值。缺项留给本人补。
4. 可勾选常规招聘隐私声明。遇竞业、背调授权立即停下交本人。来源问卷优先选真实渠道，无法匹配时选适当中性选项。
5. 遇短信验证先预填手机号并立即 `handOff()`，本人验证后接回同一标签页。可用 iPhone 短信转发到 Mac 或 Windows 手机连接查看短信，严禁申请 macOS 完全磁盘访问权限。
6. **最终「提交」前硬停**。留标签页和单张本地截图，用三行交接「已填与已修」「待你核对／补填」「截图与请本人提交」。敏感内容只通过受保护的本地证明查看。

## 中断对账

用 `m4 list-locks` 查看待核对岗位。发送阶段超时、部分发送或检查点无法确定结果时保留 `outcome_unknown` 锁，严禁自动重试。核对邮件的已发送记录与 Message-ID，或核对 BOSS 当前聊天历史。

- 已核实送出，执行 `m4 reconcile <oid> --sent` 确认已投并解除未知锁。
- 已核实未送出，执行 `m4 reconcile <oid> --retry` 解锁，再列计划并获当次确认后重发。
- 证据不足时保持锁，汇报待对账。批次结束列已投、草稿／预填、暂停和未知项。
