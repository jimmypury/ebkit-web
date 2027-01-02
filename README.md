# ebkit-web

本机电子书转换与校订工作台。导入 PDF 或图片 ZIP，生成带文字层和书签的可搜索 PDF、可重排的 EPUB 3 和逐页识别报告。校订器支持扫描图像预处理、逐行校验、表格结构编辑和公式回验。

[使用指南](docs/web-conversion.md) · [OCR 引擎](docs/ocr-engines.md) · [Docker 部署](docs/docker.md) · [书目建档 CLI](docs/metadata-cli.md) · [模型初始化脚本](init.py)

## 快速启动

需要 Python 3.10 或更高版本，建议使用 Python 3.12。在有仓库读取权限的电脑上执行以下命令。

```bash
git clone https://github.com/jimmypury/ebkit-web.git
cd ebkit-web
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[web]'
python init.py
ebkit-web
```

Windows PowerShell 可用 `py -3.12 -m venv .venv` 创建环境，再运行 `.\.venv\Scripts\Activate.ps1`。本机专用 OCR 的预编译运行包仅适用于 Linux x86-64，其他平台见下文。

打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)，拖入 PDF 或按页码命名的图片 ZIP。每个文件对应一本书，单文件最多 512 MiB。转换完成后点“校订”检查文字和阅读顺序。按 `Ctrl+C` 停止服务。

**先试用也可以不下载附加模型。** 在初始化向导输入 `0` 跳过安装。Web 依赖已包含 RapidOCR，可配合本地版面规则运行。没有公式模型时保留公式图片，仍可手动输入 LaTeX。

已有安装升级时，在原虚拟环境重新执行 `python -m pip install -e '.[web]'` 补齐 Excel 导出依赖，然后重启工作台并刷新校订页。旧草稿和成品仍可打开。要获得过去未保存的识别行和字符证据，请从原任务发起增量转换，保留原任务中的校文。

## 处理一本长书

1. 在模型设置里选 RapidOCR 或“智能混合”。混合模式先在本机定位文字，遇到低分或异常行时再尝试已安装的专用模型。即使扫描页已有页眉文字，也会检查图像正文是否缺字。
2. 转换意外中断后点“继续转换”，程序会验证并复用已完成的识别结果。完成后点“增量转换”可选择重新识别某几页，例如 `2, 5-8`。新任务和原稿分开保存。
3. 点“质量检查”筛选疑似漏字、低置信度、公式和阅读顺序等问题。定位到识别行时可放大原图、查看字符分数、核对两路候选。逐行复核与“本页已校订”分别记录。
4. 校订器支持空闲自动保存、历史对比和恢复。需要处理重复错误时，打开“批量”，先预览差异，再选中要应用的修改。一次提交生成一个可恢复的版本。
5. 导出时可保留 PDF 原文字层，也可重建有校订的扫描页或所有适合的扫描页。检查下载报告中跳过的页码和原因。修改后的文字用于搜索和复制，扫描图像仍保留原貌。

完整步骤和数据恢复边界见[工作台指南](docs/web-conversion.md)。初次使用容器可按 [Docker 与 Compose 教程](docs/docker.md) 初始化独立的数据卷。

## 选择本机模型

运行 `python init.py` 查看用途、文件大小和安装位置。回车选择推荐组合，也可输入多个编号。确认后才下载，已通过 SHA-256 校验的模型会跳过。安装过程不会读取或上传书籍，也不会改动远程模型的开关。

| 向导编号 | 模型 ID | 用途 | 下载量 |
| --- | --- | --- | ---: |
| 1 | `pp-doclayout-v3` | 推荐。定位正文、标题、表格与插图 | 130.5 MB |
| 2 | `pix2text-mfr-1.5` | 推荐。公式转录、MathML 和视觉回验 | 119.7 MB |
| 3 | `doclayout-yolo` | 备选版面模型，使用前请了解 AGPL-3.0 许可 | 75.3 MB |
| 4 | `glm-ocr` | 本机文字转录与选区重识别 | 1.43 GB |
| 5 | `deepseek-ocr-2` | 本机第二代 DeepSeek OCR | 2.46 GB |

推荐组合约 250 MB，全部权重约 4.22 GB。选中任一本机专用 OCR 时，向导会检查共用的 llama.cpp 运行程序，Linux x86-64 可自动安装约 25 MB 的压缩包。其他平台请先安装支持所选模型的 `llama-mtmd-cli`，将环境变量 `EBKIT_MTMD_CLI` 设为可执行文件的绝对路径。安装完成后刷新页面，在“模型设置”中选择并测试引擎。

连续转换多页扫描件时，可在“模型设置”里选智能混合、GLM-OCR 或 DeepSeek-OCR 2，勾选“内存充足时，在本书内复用专用模型”。启用后会检查系统和容器可用内存，缺少 `llama-server` 或内存不够时继续逐页加载。旧版运行程序的更新方法和资源条件见[常驻推理说明](docs/resident.md)。

### 常用命令

```bash
python init.py --list                         # 列出可选模型
python init.py --dry-run --all                # 只预览，不下载
python init.py --recommended --yes            # 安装推荐组合
python init.py --models glm-ocr --mirror --yes
python init.py --all --mirror --yes           # 所有可选模型
python init.py --status                       # 离线检查安装状态
python init.py --status --models glm-ocr      # 缺少指定组件时返回非零退出码
```

版面模型来自 ModelScope。公式和专用 OCR 默认来自 Hugging Face，使用 `--mirror` 时分别改用 HF Mirror 和 ModelScope。运行程序来自 [llama.cpp b13800](https://github.com/ggml-org/llama.cpp/releases/tag/b13800)。若 GitHub 下载受限，可在联网电脑下载 `llama-b13800-bin-ubuntu-x64.tar.gz`，再传入 `--runtime-archive /path/to/llama-b13800-bin-ubuntu-x64.tar.gz`。更换下载源不会降低校验要求。

### 离线安装

将已下载的模型文件按下述结构放进同一目录，或把所有文件平铺在该目录。若尚无可用运行程序，专用 OCR 还需要原版运行压缩包。`--source` 只读取本地文件，缺失时会提示，不会自动改为联网下载。

```bash
python init.py --all --source /path/to/offline-models --yes
```

```text
offline-models/
├── pp_doc_layoutv3.onnx
├── doclayout_yolo_docstructbench_imgsz1024.onnx
├── pix2text-mfr-1.5/
│   ├── encoder_model.onnx
│   ├── decoder_model.onnx
│   └── tokenizer.json
└── ocr/
    ├── llama-b13800-bin-ubuntu-x64.tar.gz
    ├── glm-ocr/            # 模型和 mmproj 两个 GGUF 文件
    └── deepseek-ocr-2/     # 模型和 mmproj 两个 GGUF 文件
```

[专用 OCR 文件名与来源](docs/ocr-engines.md#3-安装与校验) · [版面模型](docs/web-conversion.md#本地版面引擎) · [公式模型](docs/web-conversion.md#公式识别和回验)。下载中断或校验失败后可重跑相同命令。默认安装目录是项目根目录下的 `.ebkit-web/models/`，仓库仅保留空的 `.gitkeep`。如需更改位置，在运行向导和启动服务前设置相同的 `EBKIT_LAYOUT_DIR`、`EBKIT_FORMULA_DIR` 和 `EBKIT_OCR_DIR`。请从项目根目录启动工作台。

## 校订与隐私

- **扫描处理**　先在原页点“图像处理”，对比纠偏、裁边、透视、曲面拉直、去底色与双页拆分效果。应用后在独立的本机任务重新识别，原任务、草稿和历史不变。[图像处理说明](docs/web-conversion.md#图像预处理)
- **文字校验**　在“阅读顺序”旁点“逐行校验”，按行检查低分字符、数字与单位冲突和疑似漏行。[逐行校验说明](docs/web-conversion.md#逐行校验)
- **表格**　新建或选择表格块，点“编辑表格”检测格线、拖动分隔线、合并或拆分单元格并重新识别。可单独下载 XLSX、CSV 或 HTML。[表格编辑说明](docs/web-conversion.md#表格编辑)
- **页面与目录**　识别奇偶页眉、页脚和印刷页码，在 EPUB 正文中默认排除，可在校订页恢复。支持调整阅读顺序、书目和目录书签。
- **选框与文字**　可新建、移动、缩放、重画和精调区域。选中框后按 `Delete` 删除，误删可撤销。调整后默认等待 2 秒在本机重识别。已有文字与新结果不同时，核对候选后点“采用新文字”才会替换。
- **未同步的修改**　允许本地存储时，每个标签页分别备份当前页、书目和目录。刷新后可按提示载入修改或查看冲突副本。本地备份失败时，请先保存或下载草稿。副本含书籍内容，请避免在共享浏览器里校订私人资料。
- **数学公式**　校订时可对照原图和重新渲染结果，修改 LaTeX，复制 MathML。未通过回验的公式保留原图。视觉相似度不保证数学正确。
- **离线与远程**　默认使用本机 RapidOCR，远程识图和目录决策均关闭。启用远程 OCR 后，上传、继续转换和增量转换可能发送需要识别的整页图片。校订取字只有在逐次确认后才发送选区。“本地重排”及其后续任务强制在本机处理。缓存、草稿及其历史包含书籍内容，请与原书一起保护。
- **数据存放**　`.ebkit-web/` 保存任务、密钥配置和模型，`ebook-output/` 保存本地成品，`pdfs/` 可放个人测试书。这些数据均不应提交到 Git。工作台仅供可信单用户使用，不要直接暴露到公网。使用不同端口时也不要让两个服务同时写入同一数据目录。

## 开发与测试

```bash
python -m pip install -e '.[web,dev,config]'
python -m pytest
```

测试会在临时目录生成样本。需要个人书库或额外模型的用例在缺少对应资源时跳过。浏览器回归另需 `python -m pip install playwright` 和 `python -m playwright install chromium`，也可用 `EBKIT_TEST_CHROMIUM` 指向已有 Chromium。测试使用本机模拟网关，不需要真实 API Key。

| 目录 | 内容 |
| --- | --- |
| [src/ebkit](src/ebkit/) | 转换、校订、Web 服务、书目分类与增量建档 |
| [config](config/) | 无真实凭据的配置模板 |
| [tests](tests/) | 自动化测试和合成样本生成器 |
| [docs](docs/) | 工作台、OCR、命令行和设计决策 |
| [docs/specs](docs/specs/) | [原始需求基线](docs/specs/ebook_tools_requirements_v1.0.md)与[开发规格](docs/specs/ebook_tools_dev_spec_v1.0.md) |
