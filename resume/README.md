# 简历制作

个人简历内容、照片、图片版、PDF、模板、脚本和测试统一在本目录。`content.tex` 是日常编辑入口；`resume.png` 用于日常预览和向HR发送，`resume.pdf` 用于正式投递。这里的个人文件与生成物由 `.gitignore` 排除。

在项目根目录运行：

```sh
make -C resume
make -C resume test
```

第一条命令同步生成图片和 PDF，第二条运行全部测试，使用临时样本验证，不改动现有简历或基础档案。也可以进入本目录执行 `make` 或 `make test`。

## 已有 PDF（BYO-PDF）

已有单页 PDF 可直接用作岗位材料。请先阅读 [自带 PDF 快速上手](../docs/run-local.md#自带-pdf-快速上手-byo-pdf)。从 `resume/outputs/` 登记 PDF 后，在工作台「材料与审阅」核对文件和文案。这条路径无需安装 TeX Live 或 Poppler。

## 内容与输出

首次构建将 `example.tex` 中的虚构内容复制为 `content.tex`。之后只编辑这份内容，重新构建即可；已有内容不会被初始化覆盖。

| 位置 | 用途 | Git |
| --- | --- | --- |
| `content.tex` | 当前简历正文 | 忽略 |
| `证件照.jpg` 或其他照片文件 | 简历使用的照片 | 忽略 |
| `resume.png` | 当前图片版，300dpi无损PNG，与PDF同版面 | 忽略 |
| `resume.pdf` | 正式投递用 PDF | 忽略 |
| `.build/` | 编译辅助文件 | 忽略 |
| `template.tex`、`example.tex` | 黑白单栏布局与虚构示例 | 同步 |
| `Makefile` | 编译及全部测试入口 | 同步 |
| `scripts/import_basic.py` | 基础原件导入与完整性验证 | 同步 |
| `scripts/run.py` | 隔离岗位版本、归档、当前成品切换及确认后的清理 | 同步 |
| `tests/` | 简历构建和原件导入测试 | 同步 |
| `README.md`、`.gitignore` | 查找指引与隐私边界 | 同步 |

`.gitignore` 默认忽略本目录的其他新文件，避免额外的岗位底稿、照片或导出件进入 Git。通用脚本和测试放在对应目录；需要同步新的模板或配置时，明确加入白名单。

编译或图片导出失败会报错，保留上一份成功的图片和 PDF。当前限定单页，超过一页时停止导出，避免图片遗漏后续页；调整内容后重新构建。日常默认在右侧预览 `resume.png`，内容增加后需重新检查版面。

当前PNG和PDF通过同一个`.current`目录指针读取，成功后一次切换；这两个稳定文件名仍可直接打开。首次从旧的普通文件迁入时，旧成品先保留在`.build/legacy-preview-*`。日常构建的已切换快照在`.build/preview-*`，均为本地构建缓存；不要在指针仍引用它们时手动删除。

每次构建成功后，打开最新的 `resume.png` 核对版面，并保留同次构建的 PDF 用于正式投递。

## 排版标准

拟写或审核页眉的求职意向时，核对岗位、城市与到岗安排。岗位名取自本次 JD，目标城市和到岗安排按本人的最新确认填写。

采用 A4 单页、白底黑字、单栏布局，页边距上 7 mm、下 11 mm、左右各 13 mm。

| 元素 | 模板参数 |
| --- | --- |
| 页眉 | 姓名用 24 pt 黑体加粗，下留 7 pt。性别一行，电话与邮箱同排，字号 11 pt、基线间距 15.5 pt。下方用 `\ResumeIntent{岗位}{城市}{到岗安排}` 绘制意向行，额外留 3 pt，标签和岗位加粗。左右两列顶部定位，左侧信息块从顶部内缩 3 mm。 |
| 证件照 | 将 `\ResumePhoto{证件照.jpg}` 作为页眉的第三个参数。照片等比放进 25 × 35 mm 框，右缘与正文边界对齐。照片路径以编译目录为准。 |
| 栏目标题 | 14 pt 黑体加粗，底部用细横线，标题前后约留 8 pt 和 2.5 pt。 |
| 正文 | 10.5 pt 宋体，基线间距 14.0 pt，左对齐。使用默认字距，保留中英文和数字之间的自然间隙。 |
| 项目与条目 | 项目之间使用 `\ResumeProjectGap` 留出 7.5 pt，每个项目的条目之间约留 2.2 pt。 |

出图时核对 PDF 为一页 A4、中文文本可提取，PNG 与 PDF 来自同一次编译。用整页图检查页眉对齐、项目换行和手机端阅读效果。试排基线为正文 11 pt、基线间距 14 pt、四边 14 mm。当前正文试排超页，先收紧栏目间距，再调整正文与页边距，落地参数见上表。后续稿件超页时，优先微调栏目和项目间距。

字号、页边距和单页布局参考职业中心建议，中文字体和栏目对齐参考国内就业指导。本模板的 7 mm 上边距来自实际版式调整，照片采用一寸证件照尺寸。 [西北大学职业中心](https://www.northwestern.edu/careers/jobs-internships/resumes/) · [国家大学生就业服务平台](https://ncgxy.ncss.cn/ncss/zd/jl/202209/20220916/2217283456.html) · [山东大学简历指导](https://www.epe.sdu.edu.cn/info/1185/4841.htm) · [一寸照片尺寸](https://www.ks.gov.cn/kss/gsgg/202604/605fe8e8789341d792bce2bee39851dc.shtml)

## 每个岗位的隔离输出

拿到 JD 后，先核对资格、选择项目和安排篇幅，再按下列步骤保存这一岗的版本。

写作由Agent依据Skill完成，以下工具负责文件与制作，不判断事实是否真实或简历是否已通过审核。先准备本次JD、正文（可先用明确占位的底稿）及来源记录：

```sh
python3 resume/scripts/run.py prepare --name "日期_公司_岗位" \
  --jd "岗位.md" --jd "岗位截图.png" \
  --content "本次正文.tex" --sources "本次来源.md" --asset "resume/证件照.jpg"
```

`--jd`可重复，只有文本时传一项；不需要照片时省略`--asset`。模板来自本模块，只有明确传入的依赖会按原文件名复制，正文中的照片引用也应使用该文件名。不自动拷贝其他个人资料。命令返回JSON，`run`是本次运行目录，同名岗位自动递增`_v001`、`_v002`，不覆盖旧版本。验证时可用`--module /隔离目录/resume`，该目录先放入通用`template.tex`。

运行空间为`.build/runs/<版本>/`，正文、模板和选定依赖在`work/`，JD在`work/JD/`，来源在`work/来源记录.md`；Agent可继续编辑正文，在`work/notes/`保存本次研究与独立审核。编辑完成后，只登记本次确由Agent创建或编辑的文件，不把用户已有文件或整个工作区登记为可清理资产：

```sh
python3 resume/scripts/run.py track "/本次/run" work/content.tex work/来源记录.md work/notes
python3 resume/scripts/run.py build "/本次/run"
python3 resume/scripts/run.py status "/本次/run"
```

`build`在本次空间编译、检查单页并生成300dpi图片，成功后以完整目录保存到`outputs/<版本>/`，状态为`awaiting_review`。版本包五类材料为`JD/`、`resume.png`、`resume.pdf`、`LaTeX/`及`来源记录.md`；`LaTeX/`保有正文、模板、选定依赖和独立`Makefile`，复制到隔离位置后运行`make`即可重建。成功保存的版本不可再次构建覆盖，改稿应另建版本。

完成事实审核、图片视觉检查及PDF文本检查后，再更新当前图片和PDF：

```sh
python3 resume/scripts/run.py publish "/本次/run"
```

此步骤只更新两份当前成品，不改写日常`content.tex`。多个运行可独立研究和构建，当前成品切换由文件锁串行完成。工具检测到已有成品被改动、指针不完整或异常链接时会停止，保留原状态供核对；不要强行删除后重试。版本包是当前指针的依赖，不能搬走或删除。

编译、超页、图片或归档失败时，状态为`failed`并保留输入及停点，已有版本和当前成品不受影响。修正本次`work/`中的问题并登记改动后，可对同一run重试`build`。

若版本包已完整保存但状态写入中断，`status`或重试`build`会用保存前登记的完整清单核对并恢复；不一致时停止，不把任意同名目录当作本次成品。清理前同样核对版本包中的全部材料，缺失或改动了JD、模板、照片或来源记录时保留恢复输入。暂停时：

```sh
python3 resume/scripts/run.py pause "/本次/run" --reason "待确认的关键事实"
```

只有用户确认本次成品可用后才执行：

```sh
python3 resume/scripts/run.py cleanup "/本次/run" --confirm-usable
```

清理仅删除本次清单登记、且内容未再变动的`work/`文件；不会删除版本包、原始输入、其他运行、历史版本或方法参考库。外来或后来改动的文件保留在`preserved`中，状态为`confirmed`；全部可清理临时文件移除后为`cleaned`，仍保留极小的状态记录。遇到符号链接或越界清单时整体停止清理。不要为通过清理而重新登记保留下来的用户文件。

## 基础资料从哪里找

教育、基本信息、原件和项目来源可从已授权的个人资料查找；核对所需事实后选入 `content.tex`。事实及来源记录与面向岗位的简历表达分别维护。

导入工具集中在本模块，但仍把原件与清单保存到项目根目录 `.local/`。在项目根目录按已批准的选择清单执行：

```sh
python3 resume/scripts/import_basic.py .local/discovery/basic-materials.json
```

工具按单进程使用，同字节去重、不同版本保留，重复运行保留已有档案与人工备注。

## 依赖与验收

构建使用 Python 3、`make`、XeLaTeX 和 latexmk，以及 TeX Live 中的 ctex、geometry、enumitem、graphicx、titlesec、Fandol 和 TeX Gyre 字体；图片导出使用 Poppler 的 `pdfinfo`、`pdftoppm`。测试另需`pdftotext`。文件锁使用 macOS／Linux提供的`flock`，运行时不依赖旧资料库。

示例已验证为一页 A4，字体嵌入、中文可提取。目录迁移已逐文件核对哈希，迁移前后 PDF 的文本与渲染图一致。测试覆盖人工内容保留、失败保护、恢复、中文与空格路径、Git 隐私排除，以及原件导入的版本和中断处理。
