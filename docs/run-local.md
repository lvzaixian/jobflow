# JobFlow 本地运行指引

## 1. 首次部署与环境自检

在项目根目录，macOS/Linux 使用 `.venv/bin/python -m jobflow`，Windows PowerShell 使用 `.venv\Scripts\python.exe -m jobflow`。首次部署需要 Python 3.9.6+。把项目文件夹交给本地助手打开，或在项目根目录执行下列命令。

| 操作 | macOS / Linux | Windows PowerShell |
| --- | --- | --- |
| 只读环境预检 | `python3 bootstrap.py --check` | `py -3 bootstrap.py --check` |
| 启动合成演示 | `python3 bootstrap.py --demo` | `py -3 bootstrap.py --demo` |
| 初始化并启动 | `python3 bootstrap.py --init --start` | `py -3 bootstrap.py --init --start` |
| 检查正式工作台环境 | `.venv/bin/python -m jobflow doctor` | `.venv\Scripts\python.exe -m jobflow doctor` |

浏览器打开命令输出的本地地址即可体验。默认端口为 `8787`，正式工作台已运行时可用 `--demo --port 8788` 另开演示。演示库位于 `.venv/jobflow-demo/jobflow-demo.db`。初始化把六项技能投影至 `.workbuddy/skills/`、`.agents/skills/` 和 `.claude/skills/`。支持软链时链接原文，其他情况使用带管理标记的副本。宿主也可按 [AGENTS.md](../AGENTS.md) 读取技能原文。

## 2. 工作台生命周期与可选组件

以下子命令在 Windows PowerShell 中使用 `.venv\Scripts\python.exe -m jobflow` 前缀。

```bash
.venv/bin/python -m jobflow web start
.venv/bin/python -m jobflow web status
.venv/bin/python -m jobflow web open
.venv/bin/python -m jobflow web ensure
.venv/bin/python -m jobflow web stop
```

默认地址 `http://127.0.0.1:8787`。`start` 脱离终端运行，`ensure` 复用健康工作台，必要时拉起，`stop` 核验服务身份后停止。关机自然停止。助手在面向工作台的技能开始时先用 `.venv/bin/python -m jobflow web ensure`。

```bash
.venv/bin/python -m jobflow web start --demo
.venv/bin/python -m jobflow web open --demo
```

首次进入演示或空库时，工作台会显示新手引导，之后可从顶栏重看。

### 安装浏览器组件 ego-browser

1. macOS 或 Windows 从 [Ego Lite 官网](https://lite.ego.app/) 下载与系统架构相符的应用，安装并完成首次启动设置。Linux 先在官网下载页查看有无适配构建。
2. 重开终端，运行 `ego-browser --version` 检查版本，再运行 `ego-browser skill` 检查使用指南能否显示。若找不到命令，macOS 用 `command -v ego-browser` 并检查 `~/.local/bin` 是否在 PATH，Windows PowerShell 用 `Get-Command ego-browser` 并确认首次设置已完成。已安装旧版但缺少 `skill` 命令时，可运行 `ego-browser upgrade`，再重新校验。
3. 让助手运行 `.venv/bin/python -m jobflow auth status` 查看连接状态。需要浏览器渠道时再登录所选平台。

BOSS、小红书、实习僧采集与浏览器官网采集、预检及填表需要 Ego Lite。直连公司官网的 HTTP 采集、邮件直投、本地简历生成和审阅可在免浏览器模式使用。没有适配的 Linux 构建时，可以先使用这些功能。

<a name="自带-pdf-快速上手-byo-pdf"></a>

### 自带 PDF 快速上手（BYO-PDF）

1. 准备一份可打开、无密码的单页简历 PDF。在工作台把首个岗位标为「想投」。
2. 让助手查出岗位 ID（`m3 list-queued --json`），用以下命令附加你指定的文件。

   ```bash
   .venv/bin/python -m jobflow m3 attach-resume <oid> --pdf <path>
   ```

   Windows PowerShell 使用 `.venv\Scripts\python.exe -m jobflow` 前缀。把占位符换成实际岗位 ID 和 PDF 路径，含空格的路径加引号。命令校验单页、归档副本并关联到材料草稿。可加 `--check-ats` 检查 PDF 是否有可提取文本。
3. 让助手补齐渠道文案及必要附件，再到「材料与审阅」检查。PDF 可直接预览，无需为它生成 PNG，也无需安装 TeX Live 或 Poppler。

需要 LaTeX 自动排版时，按[简历引擎的系统依赖](../resume/README.md#依赖与验收)准备 TeX Live、latexmk 和 Poppler，再运行体检。

### 连接与授权

```text
.venv/bin/python -m jobflow auth status [--live] [--json]
.venv/bin/python -m jobflow auth browser <boss|xhs|shixiseng|portal|all> [--portal-url URL]
.venv/bin/python -m jobflow auth browser <platform> --resume
.venv/bin/python -m jobflow auth mail --open-guide
.venv/bin/python -m jobflow auth mail
```

- 交互任务需要登录时，助手打开准确页面并 `handOff()`，提供最少操作。本人回复「好了」后接回并核验 DOM 登录态，解除 `auth_expired` 冷却并接续检查点。风控冷却和验证码须人工处理。BOSS 接管时核查并关闭默认打招呼语。官网按需登录。
- 邮箱缺凭据时打开网页邮箱授权入口。本人在工作台「连接与授权」或终端隐藏输入填写授权码。连接会实测 SMTP 与 IMAP（163/126 含 RFC 2971 `ID`），以 `0600` 权限保存 `.local/mail.env`。已有配置可先验证再决定是否更新。
- 官网短信验证先预填手机号，即时交接，本人输入后接回原标签页。可开启 iPhone 短信转发到 Mac，或用 Windows 手机连接。无需申请 macOS 完全磁盘访问权限。

## 3. 从建档到已投

1. **建档和意向**。旧简历、点名的目录与外链、口述问答都可起步，整理到 `.local/profile.md` 和 `.local/m1/`。方向未定可先试探寻岗。可选的 `.local/sensitive-profile.yaml` 以 `0600` 保存（离线编辑用 `config/sensitive-profile.example.yaml`）。首次意向用简短访谈生成 `.local/m0-intent.yaml`，后续只改点名的字段，搜索哈希变化才重建 M2 基线。
2. **岗位与定时**。首次运行 `.venv/bin/python -m jobflow m2 refresh`，官网与浏览器并行，按 48 小时来源缓存探活并补采延迟官网。完成后在单一宿主设置 [双频定时](prompts-and-schedule.md#二在同一个宿主设置两种定时任务)。轻扫用 `.venv/bin/python -m jobflow m2 sweep --authorized-only --compact`，轮转查询，遇互斥或无需评估的 `needs_ai=no` 即结束。未授权渠道静默跳过。小红书正文去噪，原文保留在 `sources.raw_jd`，可用 `db clean-jds` 回填格式化 JD。
3. **备料**。在「岗位」标为想投，再请助手先试做 1–2 岗或处理选中批次。官网先 `m3 inspect-portal <oid>`。用 `m3 build-resume <oid> --tex <file.tex> --replace-latest` 重做同日版本，有照片时加 `--asset resume/证件照.jpg`。保留模板宏、校验精确 A4 单页 PDF 和 300dpi PNG，已投版本保留独立快照。
4. **审阅**。在「材料与审阅」并排核对简历与文案，可用 `⌘↵` 逐份通过、批量通过完整材料，或让助手按需查硬伤。材料齐备、目标合法才可通过。
5. **发车和对账**。助手先运行 `m4 plan`，核对目标、邮箱格式、模式及全部附件名与大小。本人明确确认后执行已确认批次。仅 `approved` 材料可进 M4。邮件和 BOSS 自动发送须传 `--confirm`，默认分别为存草稿和预填。官网上传解析、补填并硬停在提交前，留页给本人点击。本人确认提交后运行 `m4 mark-applied <oid> --channel portal`，需要确认页截图时加 `--capture-page`。
6. **留证**。邮件有结构化回执卡，BOSS 有聊天截图，官网有预填截图和可选的提交确认图。截图目录 `.local/proofs/` 为 `0700`，文件 `0600`，均排除在 Git 外。已投岗位永不回流。若发送结果不明，先比对真实回执或聊天。确已寄出用 `m4 reconcile <oid> --sent`，确认未发才用 `m4 reconcile <oid> --retry` 解锁并重新走确认。

## 4. 开发验证

测试入口见[参与开发](../CONTRIBUTING.md)。

## 5. 本地维护

### 备份与缓存清理

在项目根目录运行 `.venv/bin/python -m jobflow data backup --output <archive.zip>`。归档包含 SQLite 一致性快照、当前 M0、`profile.md` 和 `m1/`，总输入上限为 256 MiB。它排除邮箱配置、敏感配置、对话归档、运行缓存和简历输出目录。恢复时先解压到一个空目录，再用 `--db <恢复目录>/.local/jobflow.db --m0 <恢复目录>/.local/m0-intent.yaml` 验证快照。库中指向独立简历与证明文件的引用仍指向原路径。

用 `.venv/bin/python -m jobflow data prune --older-than-days 30 --dry-run` 核对候选项。去掉 `--dry-run` 才会删除，范围限于数据库所在目录内 `xhs_posters/` 的海报缓存以及 `tmp/` 中的 `.tmp`、`.part` 文件。命令会保留数据库引用的文件，并在自动投递进行中或结果待核对时保留缓存。

可在 M0 的 `workflow.delivery.company_active_application_cap` 设置同公司在途投递提示阈值。发车表把本批与已投在途数量相加，超过你配置的阈值时显示提示。用 `m4 plan --channel email --mode auto_send` 核对邮件批次，再执行 `m4 apply-email --mode auto_send --confirm`。如果计划使用了 `--ids` 或 Gmail CLI 的 `--provider gmail`，执行时使用相同参数。材料、目标地址、渠道或附件变更后需要重新生成核对表。

### 旧库迁移

仍在使用旧版 `.local/m2/jobs.db` 与 `.local/m2/profile.yaml` 时运行 `.venv/bin/python -m jobflow migrate`，先备份到 `.local/backups/`。统一库从 schema 2 升到 3 时在迁移前自动做 SQLite 在线备份。
