# JobFlow 协作指引（Claude Code）

遵循 [AGENTS.md](AGENTS.md)，真实任务按其中的工作台、授权与隐私规范执行。

在项目根目录执行 CLI。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`。

按任务读取以下 Skill。

- [求职意向](skills/jobflow-m0-grill/SKILL.md)
- [个人资料](skills/jobflow-m1-onboard/SKILL.md)
- [寻岗更新](skills/jobflow-m2-search/SKILL.md)
- [材料准备](skills/jobflow-m3-prepare/SKILL.md)
- [按需复核](skills/jobflow-m3-review/SKILL.md)
- [投递与对账](skills/jobflow-m4-apply/SKILL.md)

投递须先通过材料审阅，再取得当次批次确认。官网停在提交前由本人操作。私有资料留在本机，`.local/` 永不提交 Git。
