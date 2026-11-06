# 个人实习求职系统

长期使用的个人资料与求职工作区。基础档案初始化已完成，LaTeX 最小工作流已获确认并跑通。

当前按 MATT 逐块讨论真实简历内容，进度在本地 `resume/brief.md`；项目与复盘资料通过原地入口按需查阅。

GitHub 私有仓库：[lvzaixian/internship-hub](https://github.com/lvzaixian/internship-hub)。

## 模块范围

| 模块 | 职责 | 当前阶段 |
| --- | --- | --- |
| 个人信息与经历库 | 集中保存个人资料，维护事实、经历与证据，支持长期对外展示与申请 | 首批基础档案与资料入口已初始化 |
| 实习机会发现与更新 | 后续按需要发现岗位、整合来源并维护变化 | 暂缓，保留历史讨论 |
| 材料制作与投递 | 根据目标 JD 和个人事实制作针对性材料 | LaTeX 示例编译已跑通；针对岗位制作及自动投递暂不纳入 |

模块先在同一项目内组织。围绕个人事实、经历、证据和目标 JD 衔接，不提前拆成多个服务或建设通用 Agent 平台。

## 当前讨论的资料链路

```mermaid
flowchart LR
    S[现有个人资料与项目成果] --> I[集中迁入的资料与证据]
    I --> F[可追溯的个人事实]
    F --> E[经历底稿]
    J[用户提供目标 JD] --> M[针对性材料制作]
    E --> M
    M --> R[用户审核并在原平台投递]
```

用户已明确：本项目成为长期个人资料主库，个人资料集中迁入；活跃项目保持原工作目录。完整历史迁移、可恢复归档与旧库清理单列后续步骤，本阶段已保存选定基础原件副本，完整历史迁移及旧库清理尚未执行。

首批只整理教育与基本信息。产品、商业、开源及论文科研经历先建立 Agent 可检索的来源入口与待办，后续各自通过具体 Spec 梳理。

## 生成简历 PDF

在项目根目录运行：

```sh
make -C resume
```

简历正文、照片、PDF、模板、脚本和测试统一在 [resume 模块](resume/README.md)。修改 `resume/content.tex` 后运行上述命令，PDF 固定为 `resume/resume.pdf`；验证入口为 `make -C resume test`。

## 架构与查找入口

| 要找什么 | 从哪里进入 |
| --- | --- |
| 简历正文、照片与生成的 PDF | [resume/README.md](resume/README.md)；日常编辑 `resume/content.tex`，查看 `resume/resume.pdf` |
| 模板、编译和资料导入工具 | `resume/template.tex`、`resume/Makefile`、`resume/scripts/` |
| 全部自动化测试 | `resume/tests/`，执行 `make -C resume test` |
| 个人基础档案、原始证明及经历来源 | `.local/README.md`；继续按来源核查事实后选入简历 |
| 当前需求、范围与协作规则 | 下列工作文件 |

`resume/.gitignore` 默认排除个人文件和生成物，只允许通用模板、说明、脚本与测试同步；`.local/` 继续整体忽略。Git 同步不包含这些个人资料，也不构成它们的备份。

## 工作文件

- [Spec 与实施计划](docs/spec.md)：已确认的 LaTeX 最小工作流与基础档案整理方案。
- [需求决定记录](docs/discovery.md)：已确认的要求、变更与后续范围。
- [业务术语](GLOSSARY.md)：统一资料、经历和材料的概念。
- [协作约定](AGENTS.md)：阶段与数据安全规则。
- [暂停的机会发现方案](docs/archive/opportunity-discovery.md)：保留探索结果，按需恢复。
- `.local/discovery/source-inventory.md`：本机私有盘点与来源位置，不进入 Git。
- `.local/`：个人基础档案、原件和来源底稿，整体不进入 Git；简历制作内容与成品集中在 `resume/`。

## 基础档案与资料入口

首批教育与基本信息已整理；个人资料从 `.local/README.md` 进入，基础档案、原件清单与其他项目待办均在本地私有区。完整历史迁移、备份及旧库清理仍未执行。

选定材料通过 `python3 resume/scripts/import_basic.py .local/discovery/basic-materials.json` 复制并核验；同字节去重、不同版本保留，重复运行不会覆盖档案。工具按单进程使用，不同时启动多个导入。

验证命令：`make -C resume test`。实际来源、完整性和独立抽核结果记录在 `.local/discovery/acceptance.json`，不进入 Git。
