# 简历制作

个人简历内容、照片、图片版、PDF、模板、脚本和测试统一在本目录。`content.tex` 是日常编辑入口；`resume.png` 用于日常预览和向HR发送，`resume.pdf` 用于正式投递。这里的个人文件与生成物由 `.gitignore` 排除。

在项目根目录运行：

```sh
make -C resume
make -C resume test
```

第一条命令同步生成图片和 PDF，第二条运行全部测试，使用临时样本验证，不改动现有简历或基础档案。也可以进入本目录执行 `make` 或 `make test`。

## 内容与输出

首次构建将 `example.tex` 中的虚构内容复制为 `content.tex`。之后只编辑这份内容，重新构建即可；已有内容不会被初始化覆盖。

| 位置 | 用途 | Git |
| --- | --- | --- |
| `content.tex` | 当前简历正文 | 忽略 |
| `photo.jpg` 或其他照片文件 | 简历使用的照片 | 忽略 |
| `resume.png` | 当前图片版，300dpi无损PNG，与PDF同版面 | 忽略 |
| `resume.pdf` | 正式投递用 PDF | 忽略 |
| `.build/` | 编译辅助文件 | 忽略 |
| `template.tex`、`example.tex` | 黑白单栏布局与虚构示例 | 同步 |
| `Makefile` | 编译及全部测试入口 | 同步 |
| `scripts/import_basic.py` | 基础原件导入与完整性验证 | 同步 |
| `tests/` | 简历构建和原件导入测试 | 同步 |
| `README.md`、`.gitignore` | 查找指引与隐私边界 | 同步 |

`.gitignore` 默认忽略本目录的其他新文件，避免额外的岗位底稿、照片或导出件进入 Git。通用脚本和测试放在对应目录；需要同步新的模板或配置时，明确加入白名单。

编译或图片导出失败会报错，保留上一份成功的图片和 PDF。当前限定单页，超过一页时停止导出，避免图片遗漏后续页；调整内容后重新构建。日常默认在右侧预览 `resume.png`，内容增加后需重新检查版面。

每次修改并成功构建后，Agent 使用 `open_in_codex` 将最新 `resume.png` 打开到当前对话右侧（`placement: right`，文件使用绝对路径），使图片预览与本次修改同步。预览工具不可用时，提供最新图片链接并说明；PDF作为正式投递文件一并更新。

照片由内容文件传入，真实照片可使用 `\includegraphics[height=23mm,keepaspectratio]{photo.jpg}`；内容中的文件路径以本目录为准。页眉采用左侧姓名与紧凑联系信息、右侧等比例照片并顶端对齐的布局。

## 基础资料从哪里找

教育、基本信息、原件和项目来源继续从 [个人资料入口](../.local/README.md) 查找；核对所需事实后选入 `content.tex`。事实及来源记录与面向岗位的简历表达分别维护。

当前按 MATT 逐块制定内容策略，讨论进度与待决问题在私有的 `brief.md`。项目与复盘从 `.local/sources.md` 的原地入口定向查阅，源资料不复制进本模块；已确认内容逐块写入 `content.tex`，未完成部分明确占位。用户提供的版式参考图私存于 `版式参考.png`，不进入 Git。

导入工具集中在本模块，但仍把原件与清单保存到项目根目录 `.local/`。在项目根目录按已批准的选择清单执行：

```sh
python3 resume/scripts/import_basic.py .local/discovery/basic-materials.json
```

工具按单进程使用，同字节去重、不同版本保留，重复运行保留已有档案与人工备注。

## 依赖与验收

构建使用 `make`、XeLaTeX 和 latexmk，以及 TeX Live 中的 ctex、geometry、enumitem、graphicx、titlesec、Fandol 和 TeX Gyre 字体；图片导出使用 Poppler 的 `pdfinfo`、`pdftoppm`。测试另需 Python 3 和 `pdftotext`。本机均已具备，无需新增安装；运行时不依赖旧资料库。

示例已验证为一页 A4，字体嵌入、中文可提取。目录迁移已逐文件核对哈希，迁移前后 PDF 的文本与渲染图一致。测试覆盖人工内容保留、失败保护、恢复、中文与空格路径、Git 隐私排除，以及原件导入的版本和中断处理。
