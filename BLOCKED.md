# BLOCKED.md

## 任务 0 基线核对（已复核一致；首次运行有宿主瞬时异常）

- 实测命令：`.venv/bin/python -m pytest -q --basetemp=.pytest_cache/tmp_run`
  - 首次运行：`103 passed / 16 failed / 297 errors`（宿主 `sitecustomize.py` 的 `_brokered_path_mkdir` 对 `mkdir(exist_ok=True)` 抛 `FileExistsError`，从 `tests/test_security_and_proofs.py:242` 起连锁报错；单独跑 `tests/test_web_api.py` 为 35 passed）。
  - 复测与改后复测：`21 failed / 392 passed / 3 errors`（两次一致），与用户基线 `392 passed / 21 failed / 3 errors` 吻合，failed/error 未超基线；判定为宿主沙箱首次运行的瞬时异常，非项目代码或改动引入。
  - 残留 21 failed 中已确认 `test_m3_resume_bridge.py` 因本机缺 `latexmk` 失败；其余失败项未逐条归因（`doctor` 另报 typst/xelatex/poppler 未就绪）。按边界不修测试、不改 `jobflow/`、不 skip/mock/删测试、不加 `|| true`、不装依赖。
- 其余基线项逐条核对一致：DB 203 行、`admitted=1` 32、`ai_fit_level>=2` 10、`/api/summary` `m0_changed: true`；boss `需要登录`（DB `auth_expired`）、xhs/portal_ego `ready`；`127.0.0.1:8788` HTTP 200；`m0 validate` 改前改后均为「求职意向已配置」。
- 用户消息在「验收（改前失败、改后通过，贴两次）：」处截断，未给出具体验收命令；按任务 1 字面字段要求自造只读断言做改前/改后两次验证，证据在 `PROGRESS.md`。

## 待决 / 范围外

- BOSS 渠道 `needs_login`：定时轻扫按 `--authorized-only` 静默跳过，不弹登录窗口、不绕过验证码；需本人按主动授权流程登录后才能纳入。
- 真实投递链路未实测：webhook 已写入 `.local/notify.env`（0600），但当次无新增岗位，按「无新增不发」未外发消息；待首次新岗出现时验证。
- 与 `AGENTS.md`「全量基线后建立双频更新」的差距：`m0_changed: true`，`last_full_m0_hash` 仍为空；当前只建 3 条日内轻扫+推送，未跑 `m2 refresh --authorized-only` 全量基线。是否补齐由本人决定（应走采集命令，不手写 DB）。
- 记忆 `.workbuddy-ai/memory/2026-12-25.md` 仍记录旧 M0（旧薪资口径、无硬排除词），与本次对齐后的现役配置不一致；该文件不在允许修改清单内，仅标注待交接校正。
