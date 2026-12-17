<div align="center">

<h1>JobFlow</h1>

<p><strong>本地优先、由通用 AI 助手驱动的一站式实习与求职工作台。</strong></p>

<p>
  <img alt="V3.2" src="https://img.shields.io/badge/JobFlow-V3.2-5856D6?style=flat-square">
  <img alt="Python 3.9.6+" src="https://img.shields.io/badge/Python-3.9.6%2B-3776AB?style=flat-square">
  <img alt="SQLite Local-First" src="https://img.shields.io/badge/SQLite-Local--First-146C94?style=flat-square">
  <img alt="Tests 379+" src="https://img.shields.io/badge/Tests-379%2B-238636?style=flat-square">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-B7791F?style=flat-square"></a>
  <br>
  <img alt="WorkBuddy / Antigravity / Claude Code / Codex / Cursor" src="https://img.shields.io/badge/AI%20助手-WorkBuddy%20%2F%20Antigravity%20%2F%20Claude%20Code%20%2F%20Codex%20%2F%20Cursor-475569?style=flat-square">
</p>

<p>
  <a href="#一句话交给助手">一句话交给助手</a> ·
  <a href="#给-ai-助手的部署协议">给 AI 助手的部署协议</a> ·
  <a href="#界面预览">界面预览</a> ·
  <a href="#核心闭环">核心闭环</a> ·
  <a href="#安全与留证">安全与留证</a> ·
  <a href="#手动启动">手动启动</a> ·
  <a href="#文档索引">文档索引</a>
</p>

<img src="docs/assets/demo-jobs.png" width="100%" alt="JobFlow 岗位工作台，含七列流程图、多渠道岗位池与清洗后的 JD 阅读区">
<p><sub>岗位工作台 · 七列流程图、多渠道岗位池与 JD 阅读区 · 100% 合成演示数据</sub></p>

</div>

> [!IMPORTANT]
> **开始前只需确认 1 件事**
>
> JobFlow 需要能读写本地项目文件并执行 CLI 的 AI 助手。网页版 ChatGPT、Kimi 和 DeepSeek 无法直接读取本机文件或执行 JobFlow 命令。
>
> 想用中文图形界面，选 WorkBuddy 或 Antigravity。习惯编辑器或终端，选 Claude Code、Codex 或 Cursor。

## 一句话交给助手

复制给本地 AI 助手，将括号里的模式换成你的选择。

> 请克隆 https://github.com/lvzaixian/internship-hub.git，按 README 的部署协议启动工作台（先看合成演示／正式初始化），完成对应的环境与启动自检，并把可打开的地址发给我。

| 你的起点 | 可以直接对助手说 |
| --- | --- |
| 只有一份简历 | 用我指定的这份简历建立个人资料。如果它是单页 PDF，就用它准备首份投递材料。 |
| 方向还没想好 | 先问我几个问题，帮我选出一组可试的岗位方向和筛选条件。 |
| 项目分散在电脑与外链 | 用我点名的目录和链接建立经历索引，让每段经历都能回查来源。 |
| 想先看演示 | 启动合成演示库，带我从挑岗走到材料审阅。 |

## 给 AI 助手的部署协议

以下步骤供 Claude Code、Codex、Antigravity、WorkBuddy 和 Cursor 执行。已有检出时直接使用项目根目录。模式未指定时先启动合成演示，等用户明确选择正式使用后再创建正式库。

### Step 1 · 核对环境并启动

先识别系统平台。macOS/Linux 运行 `python3 --version`，Windows PowerShell 运行 `py -3 --version`。最低版本为 Python 3.9.6。

| 模式 | macOS / Linux | Windows PowerShell |
| --- | --- | --- |
| 合成演示 | `python3 bootstrap.py --demo` | `py -3 bootstrap.py --demo` |
| 正式初始化 | `python3 bootstrap.py --init --start` | `py -3 bootstrap.py --init --start` |

引导脚本创建 `.venv` 并安装 `requirements.txt`。正式模式初始化本地库，将六项 Skill 投影到 `.workbuddy/skills/`、`.agents/skills/` 和 `.claude/skills/`，并启动脱离式工作台。默认地址为 [http://127.0.0.1:8787](http://127.0.0.1:8787)。确认命令成功、打开终端打印的地址，并核实运行模式。演示只使用合成数据和独立库。

### Step 2 · 环境体检与可选组件

正式模式执行 `.venv/bin/python -m jobflow doctor`，Windows 执行 `.venv\Scripts\python.exe -m jobflow doctor`。演示模式执行 `python3 bootstrap.py --check` 或 `py -3 bootstrap.py --check` 检查运行环境，以演示页正常打开作为启动验收。

- 运行 `ego-browser --version` 检查 [Ego Lite](https://lite.ego.app/)。安装后可按需连接 BOSS 直聘、小红书、实习僧，以及需要浏览器的公司官网。安装与 PATH 排查见[浏览器组件说明](docs/run-local.md#安装浏览器组件-ego-browser)。
- 缺少浏览器组件时，先用 HTTP 直连官网、邮箱直投和本地备料。
- 已有可打开的单页 PDF 时，优先走[自带 PDF（BYO-PDF）](docs/run-local.md#自带-pdf-快速上手-byo-pdf)。仅当用户需要 LaTeX 自动单页排版时，引导安装 TeX Live（含 `latexmk`）及 Poppler。

### Step 3 · 按需授权与交接

此步骤只用于正式模式。以下子命令使用本平台的虚拟环境解释器加 `-m jobflow` 执行。

1. 先执行 `auth status` 查看渠道状态，按用户本次目标选择所需渠道。
2. 浏览器渠道使用 `auth browser <platform>`，平台标识为 `boss`、`xhs`、`shixiseng` 或 `portal`，官网可追加 `--portal-url URL`。助手备好页面并交还用户登录或扫码。用户完成后，用 `auth browser <platform> --resume` 核验并接续。
3. 邮箱缺少授权时，运行 `auth mail --open-guide` 打开指引。授权码由用户在工作台「连接与授权」或 `auth mail` 的隐藏输入中填写。验证完成后回报连接状态。

### Step 4 · 按需串联六项内置 Skill

按用户当前目标打开对应 Skill，读取仓库里的执行说明。首次完整配置通常从已有资料和意向开始。

| Skill | 触发场景与交付 |
| --- | --- |
| [M1 · 个人资料](skills/jobflow-m1-onboard/SKILL.md) | 用户提供简历、目录或作品链接。整理可回查的经历与来源。 |
| [M0 · 求职意向](skills/jobflow-m0-grill/SKILL.md) | 用户要明确或调整方向。确认岗位、城市、时间和筛选条件。 |
| [M2 · 寻岗与更新](skills/jobflow-m2-search/SKILL.md) | 用户要找岗位。首轮运行 `m2 refresh`，完成后按[双频定时指引](docs/prompts-and-schedule.md#二在同一个宿主设置两种定时任务)在同一宿主设置全量更新与轻扫。 |
| [M3 · 材料准备](skills/jobflow-m3-prepare/SKILL.md) | 用户在工作台把岗位标为「想投」。准备单页简历和渠道文案，送入「材料与审阅」。 |
| [M3 · 材料复核](skills/jobflow-m3-review/SKILL.md) | 用户主动要求复核。检查事实、岗位匹配和附件等硬伤。 |
| [M4 · 投递与记录](skills/jobflow-m4-apply/SKILL.md) | 有已审材料且用户要求投递。生成批次计划，逐渠道执行并回填留证。 |

### Step 5 · 执行红线

- `.local/`、`resume/content.tex`、个人证件照、真实材料与凭据永不提交 Git。
- M2 刷新和过期清理都必须保留已投状态，已投岗位永不回流「发现岗位」。
- 对外发送前先由用户在工作台通过材料审阅，再展示 `m4 plan` 的公司、岗位、渠道、目的地、全部附件名和体积及邮箱校验结果。取得当次明确确认后才能执行带 `--confirm` 的批次。
- 公司官网固定 `fill_and_pause`，停在提交按钮前，由用户核对并亲手提交。遇验证码立刻交还本人。

## 界面预览

以下界面均使用合成演示数据。从顶栏「🧭 新手引导」可以重看 9 步聚光灯引导。

| 新手引导 | 个人资料 | 材料与审阅 |
| --- | --- | --- |
| [![新手引导与七列流程图](docs/assets/demo-tour.png)](docs/assets/demo-tour.png) | [![个人资料脉络图与简历底稿](docs/assets/demo-profile.png)](docs/assets/demo-profile.png) | [![单页简历与渠道文案并排审阅](docs/assets/demo-review.png)](docs/assets/demo-review.png) |
| 9 步聚光灯引导，沿流程图了解助手与工作台如何配合。 | 从资料脉络图查经历，看单栏 A4 简历底稿，并在协作面板按需扩充。 | 并排查看单页简历和渠道文案，就地微调后通过审阅。 |

## 核心闭环

本地助手执行 CLI，Python 包管理流程，单个 SQLite 数据库保存岗位与投递状态。你在同一个工作台挑岗、审阅、确认和查看回执。

```mermaid
flowchart LR
    M1["个人资料"] --> M2["多渠道寻岗与定时更新"]
    M0["求职意向"] --> M2
    M2 --> Select["工作台挑岗"]
    Select --> M3["定制单页简历与渠道文案"]
    M1 -.-> M3
    M3 --> Review["一屏审阅"]
    Review --> M4["两级闸门与三路留证"]
```

| 闭环 | 你与助手如何配合 |
| --- | --- |
| 建档与定意向 | 你指定资料与目标，助手整理已核实的事实和筛选条件。 |
| 寻岗与更新 | 助手汇聚官网、BOSS、小红书、实习僧岗位并定期更新，你在 JD 阅读区挑选想投岗位。 |
| 备料与审阅 | 助手按岗位准备单页简历与渠道文案，你在同一屏检查和修改。 |
| 投递与记录 | 你通过材料审阅并确认当批计划，助手依渠道设置执行并记录结果。 |

## 安全与留证

| 渠道 | 执行策略 | 留证 |
| --- | --- | --- |
| 邮箱直投 | 默认 `draft_only` 存草稿。启用 `auto_send` 后，按确认的收件人和附件发出。 | 发送后记录结构化邮件回执，先记账再同步已发送邮件。 |
| BOSS 沟通 | 默认 `prefill_only` 预填。启用 `auto_send` 后，按已确认的计划沟通并核验发送结果。 | 发送核实后保存聊天截图。 |
| 公司官网网申 | `fill_and_pause` 先上传简历，补齐表单与开放题，停在提交前。 | 保存预填停页截图，用户提交后可补录确认页。 |

**本地优先**。工作台默认仅监听回环地址。个人资料、SQLite 正式库和凭据保存在本机，受保护的简历正文与证明截图同样排除在 Git 外。岗位及材料按所选渠道和授权范围流转。演示库使用独立的合成数据。

| 六个可靠性边界 | 对应保障 |
| --- | --- |
| 本机工作台 | 脱离式常驻、授权 I/O 锁外执行、损坏配置降级提示。 |
| SQLite | WAL、有界写重试、升级前在线热备，读取请求零业务写入。 |
| 浏览器与子进程 | 调用有超时，清理进程组，错误信息脱敏。 |
| 寻岗更新 | 互斥、游标轮转、防误过期熔断，已投状态持续保留。 |
| 材料与审阅 | 编译限时，保留已投快照，审核及发前检查材料完整性。 |
| 投递与对账 | 整批预检，外发前记录意图，未知结果锁定待核实。 |

## 手动启动

在克隆后的项目根目录运行。两种模式任选其一，打开终端打印的地址。已有工作台占用默认端口时，可给另一种模式加 `--port 8788`。

**macOS / Linux**

```bash
# 合成演示
python3 bootstrap.py --demo

# 正式初始化与体检
python3 bootstrap.py --init --start
.venv/bin/python -m jobflow doctor
```

**Windows PowerShell**

```powershell
# 合成演示
py -3 bootstrap.py --demo

# 正式初始化与体检
py -3 bootstrap.py --init --start
.venv\Scripts\python.exe -m jobflow doctor
```

### 目录结构

```text
.
├── bootstrap.py    # 初始化、宿主技能安装与工作台启动
├── jobflow/        # Python CLI、采集、备料、投递与本地工作台
├── skills/         # 六项跨宿主 Skill 的源文件
├── config/         # 可公开的配置示例
├── resume/         # 简历模板与 A4 单页编译工具
├── docs/           # 运行指引、规格与合成演示截图
└── tests/          # 核心回归测试
```

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [本地运行与迁移](docs/run-local.md) | 部署、环境检查、授权、自带 PDF 与工作台生命周期 |
| [常用口令与定时任务](docs/prompts-and-schedule.md) | 对话示例、宿主选择和双频调度 |
| [系统规格](docs/system-plan.md) | 架构、数据模型、模块规格和可靠性边界 |
| [术语表](GLOSSARY.md) | 岗位状态、审阅与投递术语 |
| [贡献指南](CONTRIBUTING.md) | 开发环境、合成数据、测试和提交约定 |
| [MIT 许可证](LICENSE) | 许可全文 |

### 开发验证

```bash
python3 bootstrap.py --init --with-pytest
.venv/bin/pytest tests/ -q
make -C resume test
```

JobFlow 以 [MIT 许可证](LICENSE) 发布。
