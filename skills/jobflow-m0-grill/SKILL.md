---
name: jobflow-m0-grill
description: >-
  Configure JobFlow M0 with a compact first-time interview or patch an existing
  intent directly. Keep one-off filters out of persistent search configuration.
---

# JobFlow M0 求职意向

在项目根目录执行 JobFlow 命令。macOS/Linux 用 `.venv/bin/python -m jobflow`，Windows PowerShell 用 `.venv\Scripts\python.exe -m jobflow`（下文示例按平台替换前缀）。

先运行 `.venv/bin/python -m jobflow web ensure`。检查 `.local/m0-intent.yaml`，按下面的优先级分流。

- **本次临时过滤**。例如「今天先只看上海的」，在本次查询或结果视图应用，严禁修改 YAML 或全量基线哈希。
- **模式 A**。配置缺失、为空或仍是示例模板时启动首次访谈。
- **模式 B**。已有真实配置时直接局部微调，严禁重跑访谈。配置解析失败时定位受影响的字段，保留已有意向。

## 模式 A · 首次访谈

先读 M1，预填已知学历、毕业年份、最早到岗、出勤和可持续时长，跳过已知问题。

**方向尚不明确**。根据已有 M1 的经历、技能与时间条件，主动给出 2–3 个现实可行的实习方向并说明依据。让用户选试探方向，薪资、岗位细类等可暂留待定，仅将已确认的硬条件设为硬筛。用试探方向跑第一轮 M2，再看岗位反馈收敛。

1. 用 1–2 轮询问尚未明确的城市与远程、主攻与保底方向、实习或全职、到岗与出勤、薪资底线、外包态度和硬排除项。
2. 写入前必问 1 轮开放偏好，允许答「先这样」。给出四种具体取舍。
   - 更想去大厂核心组，还是去小型 AI 创业团队做从零到一？
   - 能否接受较多杂务或 996？转正机会是不是硬要求？
   - 理想团队在别的城市或低于薪资下限，愿意放宽哪条？
   - 有哪些最想长期关注的公司？
3. 按 `config/m0-intent.example.yaml` 写入 `.local/m0-intent.yaml`，对齐 `collect`、`rules`、`semantic`、`target_tracks`，确保 `collect.keywords.en` 只含英文搜索词。保留 `workflow` 安全默认，除非用户指定。
4. 用 `.venv/bin/python -m jobflow m0 validate` 校验配置，再计算 `m0_search_hash`，将生成的 `m0_search_hash` 写入 YAML 作为派生快照并在汇报中列出。运行期以重新计算的哈希为准，M2 基线记录到 SQLite。基线寻岗交给 `jobflow-m2-search`。

## 模式 B · 局部微调

仅修改指定字段及必要联动项。例如新增方向时同步轨道、搜索词与语义目标，修改投递档位只改 `workflow`。校验并在搜索条件变化时更新 YAML 的派生哈希后，用三行汇报「原值」「新值」「影响」。只有 `m0_search_hash` 变化才提醒执行 `m2 refresh`，纯工作流开关无需重扫。

汇报配置时只列求职条件和校验结论，原始敏感值留在本机。
