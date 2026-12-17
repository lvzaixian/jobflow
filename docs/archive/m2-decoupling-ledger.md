# M2 V2 独立发行解耦台账

本台账记录当前 Wave 2 工作树的依赖点，供未来拆仓使用；不是已完成独立发行的声明。行号为本轮检查时的文件内行号，后续以符号名复核。

## 1. 路径与目录结构假设

| 位置 | 当前耦合 | 拆仓处理 |
|---|---|---|
| `m2/src/m2/config.py:24–40` | 根据上级的 `m2/pyproject.toml` 或 `docs/m2-spec.md` 找根目录，回退 parents[3]；数据默认 .local/m2 | 识别独立项目根，安装版不依赖源码根；保留 M2_HOME 覆盖，默认用户私有数据目录 |
| `m2/src/m2/__main__.py:38–49,270` | 示例 YAML 从父仓 m2 子目录取；CLI 帮助绑定默认路径 | 示例改为包内资源；帮助与实际数据目录一致 |
| `m2/src/m2/web/server.py:21,264–266` | 静态资源相对模块定位，Profile 示例仍依赖父仓 | 静态资源和示例均纳入 wheel，使用统一资源解析 |
| `m2/src/m2/collectors/official_runner.py:21–26` | registry 先相对源码查找，回退父仓 m2 子目录 | 随包分发 registry，允许用户覆盖 |
| `m2/src/m2/collectors/providers.py:49–80` | 可选插件显式参数、环境变量、PATH 及同级 BossHunter 目录探测 | 独立安装优先显式配置/PATH，明确同级探测仅为开发便利 |
| `m2/README.md:7–50`、`m2/Makefile:2,10–41` | README 从父仓运行；Makefile 已使用相对 src | 修改 quickstart 为独立根目录或安装后 CLI；保留 Makefile 相对路径 |
| `m2/tests/test_core_engine.py:31–32`、`m2/tests/test_web_and_cli.py:19–20`、`m2/tests/test_official_collectors.py:113` | 测试依赖父仓示例路径及默认 registry | 改为独立 fixture / 包资源，增加安装版 smoke test |
| `m2/pyproject.toml:14–15` | setuptools 只声明 src 包查找，未显式声明静态文件、YAML package-data | 添加 package-data；实测 sdist/wheel 内容 |

## 2. 包名与品牌文案（M2/M3/实习系统）

| 位置 | 当前耦合 | 拆仓处理 |
|---|---|---|
| `m2/pyproject.toml:6–8` | distribution internship-m2，内部 import m2 | 选定独立品牌并核查包名可用性；首版可保留 import m2 |
| `m2/src/m2/web/static/index.html:8,14,31` | M2 统一岗位池、导出给 M3 | 独立品牌与通用导出文案；同步测试断言（test_web_and_cli.py:100） |
| `m2/src/m2/__main__.py:330`、`m2/README.md:1,30,36,54` | M2 CLI 环境变量、M3 消费者 | 文案去父系统依赖；保留旧环境变量兼容 |
| `m2/src/m2/exporter.py:19,60,68`、`m2/tests/test_core_engine.py:467` | m2.shortlist.v1 导出协议 | 将 M3 定位为可选下游；保留 schema_version 与字段兼容 |
| `docs/system-plan.md:22,135,146,210–213`、`docs/m2-spec.md:369–398` | 实习系统模块路线图及 M2/M3 交接 | 提炼独立产品能力与接口说明；不要复制个人系统其他模块历史 |

## 3. 定时脚本与运维模板

- `m2/scripts/launchd/com.internship-hub.m2-official.plist.template:6–19,39–41`：父仓根占位符、工作目录、PYTHONPATH、日志目录及服务标签。独立模板改用应用根、实际 Python 解释器与可配置数据目录，预建日志目录。
- `m2/scripts/launchd/com.internship-hub.m2-boss.plist.template:8–32,33–51`：同类路径及标签；每天 11:15、18:15 的本机调度，CDP 不在线安全跳过。保留人工登录与风控暂停边界。
- 两个模板均需在独立 macOS 上执行 `plutil -lint`、检查解释器依赖、日志权限和时区；Linux/Windows 提供可选调度说明，不默认启动任何采集服务。

## 4. 独立开源发行必备清单

- [ ] 由权利人确定 MIT 或 Apache-2.0，添加完整 LICENSE、版权及 pyproject license 元数据；核查依赖、素材与贡献许可。
- [ ] BossHunter 为独立可选外部插件（providers.py:89–114 已标明 PolyForm Noncommercial）。不得将其源码或二进制并入宽松许可发行；README/第三方声明注明独立安装、不包含、不改变其许可，商业用途需自行确认授权。
- [ ] 添加 GitHub Actions CI：Python 3.9 及受支持较新版本，离线 pytest、node --check、静态危险 DOM API 检查；不需要浏览器登录、真实账号或付费 API。
- [ ] PyPI 发布前构建 sdist/wheel、twine check，检查包名冲突、版本、许可证、README、静态资源、示例及 registry 是否完整；在源码目录之外安装 wheel 并验证 init、stats、静态页面和 profile API。
- [ ] 独立 .gitignore 排除运行目录、数据库、账号状态、日志、导出、密钥与缓存；审核历史而非仅工作树。
- [ ] 文档明确默认 loopback、本地私有数据、采集平台条款与人工发送边界。

## 一键拆仓执行 SOP

仅在发行授权后执行；当前工作树的 m2 尚需先正式提交并审查，subtree split 不包含未提交文件。使用独立临时目录，不改原仓历史：

```sh
set -eu
root=$(git rev-parse --show-toplevel)
dest=$(mktemp -d)
git -C "$root" subtree split --prefix=m2 -b m2-release-split
git clone --single-branch --branch m2-release-split "$root" "$dest/project"
cd "$dest/project"
```

若历史包含不宜公开的内容，改用审核过的提交快照：`git archive HEAD m2 | tar -x -C "$dest"`（在原仓根执行），然后在解出的 m2 内初始化新 Git 仓。这两种方式都不复制 .local 或未跟踪文件；不要直接复制整个父仓。仅将本台账及审核过的通用 Spec 摘要附入新仓 docs。

机械验收（完成上表修改后，在新仓根运行）：

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e . pytest build twine
python -m pytest tests -v
node --check src/m2/web/static/app.js
python -m build
python -m twine check dist/*
git ls-files
git log --stat
```

另检查全部历史/跟踪文件无个人绝对路径、私有 YAML、数据库、凭证及外部插件源代码；检查 wheel 文件列表并在全新虚拟环境安装，设置临时 M2_HOME 执行 init、stats、web，确认样例/registry/静态文件可用、测试无需外部插件。核验 launchd 模板及导出协议。只有全部通过并获准后才创建远端、推送或发布 PyPI。
