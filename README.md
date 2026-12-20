<div align="center">
  <h1>JobFlow</h1>
  <p><strong>本地优先的 AI 求职工作台</strong></p>
  <p>通用 AI 助手负责执行，工作台负责看与审，双闸门守住每次外发。</p>
  <p>
    <img alt="Python 3.9.6+" src="https://img.shields.io/badge/Python-3.9.6%2B-3776AB?style=flat-square">
    <img alt="SQLite Local-First" src="https://img.shields.io/badge/SQLite-Local--First-003B57?style=flat-square">
    <img alt="Tests 379+" src="https://img.shields.io/badge/Tests-379%2B-2DA44E?style=flat-square">
    <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-8250DF?style=flat-square"></a>
  </p>
  <img src="docs/assets/hero-banner.png" width="100%" alt="JobFlow 构造哲学：通用 AI 助手即后端引擎，本地工作台看与审，双闸门守住每次外发">
</div>

## 快速开始（交给你的 AI 助手）

打开 **Claude Code、Codex、Antigravity、Cursor、WorkBuddy** 或任意能读写本机文件并执行命令的本地 AI 助手。各客户端用法完全一致，发一句自然语言即可启动流程。

**先体验合成演示**

```text
请使用当前目录的 JobFlow 项目（如本地尚未下载，先克隆 https://github.com/lvzaixian/jobflow.git），按 README 里的部署协议启动合成演示工作台并把可打开的地址发给我。
```

**正式部署并开始配置**

```text
请使用当前目录的 JobFlow 项目（如本地尚未下载，先克隆 https://github.com/lvzaixian/jobflow.git），按 README 里的部署协议完成初始化与环境体检，打开工作台，然后一步步带我建立个人资料、设定求职意向，并按需接入渠道。
```

<details><summary><strong>🤖 给 AI 助手的自动部署与初始化协议（供助手阅读，点击可展开）</strong></summary>

1. **识别平台并启动**。在项目根目录用 `python3 --version`（Windows PowerShell 用 `py -3 --version`）确认 Python 3.9.6+。按用户所选模式执行：

   | 模式 | macOS / Linux | Windows PowerShell |
   | --- | --- | --- |
   | 合成演示 | `python3 bootstrap.py --demo` | `py -3 bootstrap.py --demo` |
   | 正式部署 | `python3 bootstrap.py --init --start` | `py -3 bootstrap.py --init --start` |

   两种模式均创建或复用 `.venv`、安装依赖并启动工作台，默认地址为 `http://127.0.0.1:8787`。演示使用独立合成库。正式初始化将六项 Skill 投影到 `.workbuddy/skills/`、`.agents/skills/` 和 `.claude/skills/`。

2. **体检并按需加装组件**。正式模式执行 `.venv/bin/python -m jobflow doctor`（Windows 用 `.venv\Scripts\python.exe -m jobflow doctor`）。
   - 用 `ego-browser --version` 检查 [Ego Lite](https://lite.ego.app/)。已安装可按需接入 BOSS 直聘、小红书、实习僧及需要浏览器的公司官网。缺少组件时可先用 HTTP 官网采集、邮箱直投和本地备料，按需查看[浏览器组件安装指引](docs/run-local.md#安装浏览器组件-ego-browser)。
   - 已有单页简历可[直接使用 PDF](docs/run-local.md#自带-pdf-快速上手-byo-pdf)。需要 LaTeX 自动单页排版时再安装 TeX Live 和 Poppler。

3. **引导完成初始配置**。正式模式打开启动输出的地址，再按 [AGENTS.md](AGENTS.md) 路由至 [skills/](skills/)，先建个人资料，再访谈求职意向。仅在用户本次需要渠道时运行 `auth status`，再按需使用 `auth browser <platform>` 或 `auth mail --open-guide` 交接授权。浏览器登录完成后用 `auth browser <platform> --resume` 核验。首次全量寻岗完成后按[定时指引](docs/prompts-and-schedule.md)设置周期更新。

4. **遵守安全红线**。`.local/`、`resume/content.tex` 等私有资料永不提交 Git，已投岗位永不回流。每批外发须先通过工作台材料审阅，再展示批次核对清单并取得当次明确确认。官网停在提交按钮前，由本人提交。遇验证码立即交还本人。完整规则见 [AGENTS.md](AGENTS.md)。

5. **核验地址并交付**。以启动输出的地址为准，演示端口冲突时可加 `--port 8788`。确认本地地址可访问后发给用户。合成演示只需启动并回传地址。正式部署汇报体检结果与影响所选功能的缺项，并接续初始配置。

</details>

## 设计哲学

- **自动化胜过伪智能**。把去重、归档和状态更新交给程序，把理解经历、筛选岗位和按岗写材料交给助手。
- **审阅聚合在一块本地工作台**。在同一处读岗位说明、挑岗位、并排核对简历与文案，并回查投递记录。
- **本地优先与两级人工确认**。资料与台账保存在本机，由你通过材料审阅，并对每一批外发做最终确认。

## 工作台预览（100% 合成演示数据）

| 多渠道岗位池与清洗后的岗位说明 | 9 步聚光灯新手引导与流程图 |
| --- | --- |
| ![岗位列表与清洗后的岗位说明](docs/assets/demo-jobs.png) | ![聚光灯新手引导与流程图](docs/assets/demo-tour.png) |
| **个人资料脉络图与单栏 A4 简历底稿** | **单页简历与渠道文案并排微调** |
| ![个人资料脉络图与简历底稿](docs/assets/demo-profile.png) | ![材料与审阅](docs/assets/demo-review.png) |

## 求职闭环

```mermaid
flowchart LR
    profile["个人资料"] --> search["多渠道寻岗与定时更新"]
    intent["求职意向"] --> search
    search --> select["工作台挑岗"]
    select --> prepare["定制单页简历与渠道文案"]
    profile -.-> prepare
    prepare --> review["一屏审阅"]
    review --> apply["两级确认投递与留证"]
```

首次打开演示或空白工作台时，可跟随 9 步新手引导。之后可从顶栏随时重看。

## 三路投递与留证

| 渠道 | 默认动作 | 批次确认后 | 留证 |
| --- | --- | --- | --- |
| 邮箱直投 | 存到邮箱草稿箱 | 按设置保存草稿或发送 | 结构化邮件回执 |
| BOSS 沟通 | 预填招呼语 | 按设置预填供本人核对或发送 | 聊天截图 |
| 公司官网网申 | 填完停在提交按钮前 | 上传简历并补填表单，由本人核对后提交 | 停页截图，可补存提交确认页 |

## 手动命令行启动

首次使用需要 Python 3.9.6+。在项目根目录运行所需模式的命令，打开终端输出的本地地址。正式启动后可运行体检。

**macOS / Linux**

```bash
# 演示
python3 bootstrap.py --demo

# 正式部署与体检
python3 bootstrap.py --init --start
.venv/bin/python -m jobflow doctor
```

**Windows PowerShell**

```powershell
# 演示
py -3 bootstrap.py --demo

# 正式部署与体检
py -3 bootstrap.py --init --start
.venv\Scripts\python.exe -m jobflow doctor
```

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [本地运行指引](docs/run-local.md) | 双平台命令、环境体检、渠道授权、已有 PDF 与维护 |
| [常用说法与定时任务](docs/prompts-and-schedule.md) | 可直接发给助手的参考说法与周期更新设置 |
| [系统架构与规格](docs/system-plan.md) | 本地数据模型、工作台接口与运行约束 |
| [术语表](GLOSSARY.md) | 工作台用语与系统状态 |
| [参与开发](CONTRIBUTING.md) | 开发环境、合成数据与测试 |
| [MIT 许可证](LICENSE) | 使用与分发条款 |

## 合规边界与免责声明

- **个人学习与本地自用**：本项目为非盈利开源的本地求职辅助工作台，仅供个人学习与自用，不提供商业代投、数据采集分发或群控服务，亦禁止用于任何违反法律法规的用途。
- **平台条款与账号风险**：第三方招聘与内容平台均有各自的服务条款与风控策略。使用浏览器渠道检索或交互可能触发人机验证、限流或账号封禁，请合理控制频率、遵守目标平台规则并自行承担相应风险。
- **技术与外发边界**：本项目不逆向接口签名，不绕过验证码或人机校验（遇风控自动暂停并交还本人处理）；默认均为邮箱草稿、BOSS 预填或官网停在提交按钮前，所有外发与填写内容均由本人审阅确认并承担全部责任。
- **无担保与权利人下架通道**：本项目依据 [MIT 许可证](LICENSE) 按“原样（AS IS）”提供，不作任何明示或暗示担保。如任何平台或权利方认为仓库中某适配模块影响其合法权益，请通过 [GitHub Issues](https://github.com/lvzaixian/jobflow/issues) 联系维护者，核实后将第一时间配合移除。
