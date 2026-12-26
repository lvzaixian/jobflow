# PROGRESS.md

## 目标／顺序／最大风险（≤10 行）
1. 目标：JobFlow 口径对齐 02、每天自动刷新、按 02 筛并把新岗推飞书群。
2. 顺序：任务 0 基线核对与 sha256 → 任务 1 M0 对齐 02 → 推送脚本与定时。
3. 最大风险：授权隐私与宿主边界越界；次风险是口径误杀、真实外发链路尚未实测。
4. 让步顺序：授权隐私 > 口径对齐 02 > 推送可用 > 做得快；「只允许」清单外一律只读。
5. 改 `.local/m0-intent.yaml` 前备份 `.local/m0-intent.yaml.bak-20261226`；每完成一项立刻更新本文件。

## 当前状态（2026-12-26 11:25，已核实）
- 任务 0：基线逐条核对一致（pytest `392 passed / 21 failed / 3 errors`）；`.local/kb.sha256.before` 已写且知识库与 skills 复核未变。首次运行的瞬时沙箱异常与不做项见 `BLOCKED.md`。
- 任务 1：`.local/m0-intent.yaml` 已按 02 对齐并备份；`m0 validate` =「求职意向已配置」；`m0_search_hash` 未动，`.local/jobflow.db` 未改。
- 推送与定时：`tools/notify_feishu.py`（纯标准库、DB 只读、无新增不发、每条≤10 岗）已配 `.local/notify.env`（0600）；3 条每日 ACTIVE 定时任务（10:30 / 14:00 / 18:20）执行 `web ensure` → `m2 sweep --authorized-only --compact` → 推送脚本。
- 待办：BOSS 渠道登录过期需本人按授权流程处理；真实外发链路待首次新岗出现时验证。

## 验收与自检证据
- 任务 1 验收（改前失败 / 改后通过，同一只读断言各一次）：
  - 改前：`FAIL ×7`（薪资底线字段、标题硬排除词、`hard_eligibility`、`focus_and_exclusions` 类目/排除/谨慎三项、`preferences` 同步）→ `RESULT: FAIL` (exit 1)
  - 改后：`PASS ×7`（同上 7 项）→ `RESULT: PASS` (exit 0)
  - 采用「建议」：把「3D」「套版」「熬夜」仅放 `semantic`，`excluded_title_keywords` 只加「单休」，符合领导拍板。
- 推送脚本自检：`--dry-run` 见 10 个候选且未写状态；首跑 `baseline_init count=10`，次跑 `no_new_jobs`，模拟无 webhook 得 `webhook_missing unseen=10`，均 exit 0 且无外发；写入 webhook 后校验 `webhook_loaded=True`，当次 `no_new_jobs` 未外发。
