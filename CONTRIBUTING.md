# 参与 JobFlow 开发

克隆仓库后，在项目根目录使用 Python 3.9.6+ 安装依赖和测试工具。以下命令适用于 macOS/Linux。Windows PowerShell 将 `python3` 换成 `py -3`，并使用 `.venv\Scripts\python.exe -m pytest tests/ -q` 运行核心测试。

```bash
python3 bootstrap.py --init --with-pytest
.venv/bin/pytest tests/ -q
make -C resume test
```

简历引擎的编译检查需要 TeX Live、`latexmk` 和 Poppler。安装和排查见[本地运行指引](docs/run-local.md)。

## 使用合成数据

涉及工作台的开发、复现和截图必须在独立的合成演示库中进行。运行 `python3 bootstrap.py --demo`，Windows 使用 `py -3 bootstrap.py --demo`，然后打开终端打印的地址。

提交前检查变更列表和附件。严禁提交 `.local/`、`resume/content.tex`、个人证件照、真实简历、账号凭据或真实投递记录。提交邮箱推荐使用 GitHub 提供的 noreply 地址，可在仓库内通过 `git config user.email` 检查。

提交 PR 时，说明改动和验证结果。界面改动可附演示库截图，问题复现请使用合成样本。
