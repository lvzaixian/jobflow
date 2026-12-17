# JobFlow V3.2 协作指引（Claude Code）

JobFlow 需要能读写本地项目文件并执行 CLI 的本地 AI 助手（WorkBuddy、Antigravity、Claude Code、Codex 或 Cursor）。网页版 ChatGPT、Kimi 和 DeepSeek 无法直接读取本机文件或执行 JobFlow 命令。

在项目根目录，macOS/Linux 使用 `.venv/bin/python -m jobflow`，Windows PowerShell 使用 `.venv\Scripts\python.exe -m jobflow`。

先读 [AGENTS.md](AGENTS.md) 并按任务选用下列 Skill。处理求职或演示任务时，参照 [运行指引](docs/run-local.md)，用 `.venv/bin/python -m jobflow web ensure` 复用或启动脱离式本地工作台。演示使用独立合成库。已有 PDF 可按[自带 PDF 快速上手](docs/run-local.md#自带-pdf-快速上手-byo-pdf)准备材料，免装 TeX Live。

| 任务 | Skill |
| --- | --- |
| 简历、目录、外链或口述建档 | [M1 个人资料](skills/jobflow-m1-onboard/SKILL.md) |
| 探索方向、配置意向或局部微调 | [M0 求职意向](skills/jobflow-m0-grill/SKILL.md) |
| 寻岗与周期更新 | [M2 寻岗](skills/jobflow-m2-search/SKILL.md) |
| 定制简历与渠道文案 | [M3 备料](skills/jobflow-m3-prepare/SKILL.md) |
| 按需查材料硬伤 | [M3 复核](skills/jobflow-m3-review/SKILL.md) |
| 批次确认、投递、留证与对账 | [M4 投递](skills/jobflow-m4-apply/SKILL.md) |

- 先在工作台通过材料，再用 `m4 plan` 展示批次并取得当次明确确认。官网填到提交前停下，由本人点击提交。
- 个人资料、凭据和留证保存在本机。按授权范围读取，敏感原值严禁回显或提交 Git。
