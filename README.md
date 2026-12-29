# ebkit 电子书转换与建档

需求基线：[`ebook_tools_requirements_v1.0.md`](ebook_tools_requirements_v1.0.md)
开发规格：[`ebook_tools_dev_spec_v1.0.md`](ebook_tools_dev_spec_v1.0.md)

Web 工作台将 PDF 或图片 ZIP 转成带文字层和书签的 PDF 及带目录的 EPUB 3。命令行提供 PDF 形态分类、书目抽取、SQLite 增量建档、路径迁移与导出。上传文件独立处理，不自动加入原有书库。

## 启动 Web 工作台

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[web]'
ebkit-layout install pp-doclayout-v3
ebkit-formula install  # 数学公式识别可选，约 120 MB
ebkit-web
```

在运行服务的电脑打开 [本机工作台](http://127.0.0.1:8765/)。支持多选和拖放，每个 PDF 或图片 ZIP 对应一本书，单文件最多 512 MiB。图片按相对路径自然排序，例如 `1.jpg`、`2.jpg`、`10.jpg`。任务完成后可分别下载 PDF、EPUB 和 JSON 报告。优先检查报告中的无文字页、目录来源和警告。未找到可靠章节时生成按页书签。

在已完成的任务上点 **校订**，可对照原页修正正文、标题、阅读顺序、脚注、图表范围和表格内容。框选后可从文字层取字或运行局部 OCR。点“书目与目录”校正标题、作者与书签。保存草稿后从校订页导出新版本。正文、图表和阅读顺序修改用于 EPUB，PDF 保留原有页面和文字层，仅同步书目和书签。详见[可视化校订](docs/web-conversion.md#可视化校订)。

EPUB 会重建中英文段落，把插图、表格和公式放回正文。原生规则表格经逐格验证后转为 HTML。旧版任务可点“本地重排”，使用已生成的 PDF 建立独立任务，不覆盖旧文件，也不调用远程模型。

**数学公式**由本机 Pix2Text-MFR-1.5 转录为 LaTeX，转成 MathML 后重绘并与原图比较。通过自动回验或人工确认的表达式写入 EPUB，保留原图供不同阅读器使用。点“校订 → 公式识别与校订”可检查两张图片、修改 LaTeX 并重新回验。任务有公式时可下载“公式包”。请核对正负号、上下标和积分限，视觉相似度无法证明数学等价。详见[公式识别和回验](docs/web-conversion.md#公式识别和回验)。

在“模型设置”里可切换本地版面引擎，选择自动时优先使用 PP-DocLayoutV3。需要 DocLayout-YOLO 时运行 `ebkit-layout install doclayout-yolo`。`ebkit-layout status` 可校验两份权重。下载仅在主动安装时发生，转换在本地 CPU 上运行。未安装权重时可以使用本地规则。详见[安装与离线说明](docs/web-conversion.md#本地版面引擎)。

默认使用随依赖安装的本地中英文 OCR，无需密钥。点击“模型设置”可单独启用识图和目录决策。两路支持 OpenAI Chat 兼容接口，分别填写 API URL、API Key 和模型名。也可从 `.env` 读取 `API_URL`、`API_KEY`，按需指定 `VISION_MODEL` 和 `DECISION_MODEL`。服务重启后读取环境文件；在页面保存的设置优先，密钥更换规则见[设计和操作说明](docs/web-conversion.md)。

服务仅供可信单用户在本机使用，不含登录鉴权。不要直接转发至公网。默认存储目录 `.ebkit-web/` 包含上传副本、成品和私有配置，应限制访问。停止服务用 Ctrl+C。可指定 `ebkit-web --port 8766 --data-dir ./my-library --env-file .env`，同一数据目录只启动一个实例。

## 仅安装建档命令行

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e . 'pytest==8.3.4' 'pyyaml>=5.4,<7'
ebook-metadata doctor
```

已验证环境包括 Linux、Python 3.12.3、PyMuPDF 1.24.14（MuPDF 1.24.11）。
下文所有命令均在项目根目录和已激活的环境中执行。`python3 entrypoints/ebook_metadata.py` 和 `ebook-metadata` 使用同一实现。

## SQLite 建档与续跑

```bash
# 本地抽取。中断后再次执行相同命令即可复用已完成的书目
ebook-metadata metadata --root pdfs --no-ai --db ebook-output/catalog.sqlite

# 从书库导出全部合并后的记录，或仅导出待复核项及有效 ISBN 的候选页
ebook-metadata export --db ebook-output/catalog.sqlite --output ebook-output/metadata.csv
ebook-metadata export --db ebook-output/catalog.sqlite --pending-only --output ebook-output/pending.csv
```

每次都计算文件 SHA-256。每本书保留最近一次可复用的抽取快照，配置摘要包括模型、路由、抽页参数及流水线版本。密钥值不参与摘要。命中时只登记所在位置，输出 `cache_hit=true`，保留抽取证据和复核状态，本次 AI 用量为零。命令输出反映该次抽取快照，`export` 读取书库累积的书目。

`--force` 忽略已有快照并重新抽取。旧库没有快照，第一次建档仍会运行抽取。含错误的记录下次重试，`--page-texts` 和 `--password-env` 不使用缓存。`--db` 与 `--no-hash` 互斥。按书提交，单本中断后从该本重新处理。

### 移动书库目录

先迁移，再对新目录建档，以免同时保留两套位置。默认只预览，使用 `--apply` 时自动创建带时间戳的 SQLite 备份，也可以通过 `--backup` 指定一个新文件。

```bash
ebook-metadata relocate --db ebook-output/catalog.sqlite --root pdfs
ebook-metadata relocate --db ebook-output/catalog.sqlite --root pdfs --apply
```

只迁移旧位置缺失、内容唯一匹配且目标未被占用的记录。输出 `backup`、`updated_locations` 和 `skipped` 及路径变更列表。存在待确认的跳过项时返回 3。迁移不会改写源 PDF 或旧的静态报告，需用 `export` 重新生成书目表。

## 使用

```bash
# 分类一个目录（默认表格输出）
python3 entrypoints/ebook_metadata.py classify --root ./pdfs

# 写出机器可读产物
python3 entrypoints/ebook_metadata.py classify --root ./pdfs --output-dir ./ebook-output

# 单文件、含逐页证据、单进程（便于排查）
python3 entrypoints/ebook_metadata.py classify --root ./book.pdf --page-stats --serial --format json

# 加密 PDF：口令从环境变量读取，不进命令行历史
EBOOK_PDF_PW=xxx python3 entrypoints/ebook_metadata.py classify --root ./enc.pdf --password-env EBOOK_PDF_PW
```

常用选项：`--workers N`（默认按 CPU 自动）、`--timeout 秒`（单文件硬超时）、
`--limit N`、`--no-hash`（跳过内容 hash）、`--samples N`（均匀抽样页数）、
`--format table|json|jsonl`。

退出码（开发规格 10.5）：`0` 完成 / `2` 参数错误 / `3` 有待复核 / `4` 有失败 / `130` 中断。

## 输出

```
ebook-output/
├── classification.json    # 报告头（版本/能力/阈值）+ 全部记录 + 跳过对象 + 汇总
├── classification.jsonl   # 每行一条记录，便于流式处理
├── summary.json           # 计数、分布、错误码统计、claims（声明未做的工作）
├── events.jsonl           # 结构化事件（seq/run_id/stage/code/severity/recoverable）
├── run.log                # 人类可读日志，同一份事件
├── review.json            # 复核清单（阻断/注意/记录三级 + 原因 + 建议 + 证据）
└── review.md              # 同一数据的可读报告；无复核问题时不生成 review.*
```

事件与日志覆盖：运行起止、发现与跳过（含原因）、每本书的分类结论、每个错误码、
每次「需人工复核」判定。密钥/口令经 `redact()` 过滤，不落盘（SEC-05）。

每条记录包含：内容身份 `resource_id`、形态 `book_type` 与置信度、文本层
`text_layer_status`、页数、内置导航归纳、页面内目录链接、加密/签名状态、
扫描清晰度与 DPI、书签适用性判定、自动标签、错误码、分阶段耗时。

真实语料实测（21 本，1.4 GB，4 进程）：

| 指标 | 结果 |
| --- | --- |
| 耗时 | 2.0 s（含全部文件 SHA-256） |
| 形态分布 | 原生 13 / 扫描 7 / 混合 1 |
| 书签适用 | 可生成 5 / 跳过（已有导航）13 / 跳过（已签名）1 / 跳过（原生）2 |
| 与独立信号一致率 | 21/21（`tests/metrics/test_real_corpus.py`） |
| 复核项 | 阻断 0 / 注意 3（低分辨率 ×2、混合 ×1）/ 记录 3（页面链接 ×2、已签名 ×1） |

## AI 元数据识别

分类走纯结构分析、不需要 AI；**书目元数据识别**可选接入多模态模型。

### 通过环境变量选择模型

`--model` 使用 OpenAI Chat 兼容接口，从当前目录的 `.env` 或 `--env-file` 加载 `API_URL` 和 `API_KEY`。系统环境变量优先。`API_URL` 可填写含 `/v1` 的基址或完整的 `/chat/completions` 地址。密钥文件建议设置权限 `600`，勿提交版本库。示例型号需替换为网关实际提供的名称。

```bash
ebook-metadata doctor --model auto/qwen3.8-flash --probe
ebook-metadata metadata --model auto/qwen3.8-flash --root ./book.pdf \
    --max-ai-pages 1 --max-ocr-pages 0 --db ebook-output/pilot.sqlite
```

`doctor --probe` 只发送文本。`metadata --model` 允许向指定服务发送候选页图片和文本，可能产生费用。示例关闭额外的整页 OCR，最多发送一张候选页图。省略 `--model` 和 `--config` 时不使用 AI。`--no-ai` 强制本地抽取，`--offline` 禁止远程请求。

### 通过 YAML 配置多个服务

也可以参考 `config/ai.example.yaml`，在 `config/ai.yaml` 中填写 `protocol`、`api_url` 和 `model`。`--config` 和 `--model` 只能选一个。
密钥不写进 YAML —— 复制 `config/ai.secrets.env.example` 为 `config/ai.secrets.env`
(已 gitignore)填入 `EBOOK_AI_API_KEY=...`。

支持的协议:

| protocol | 请求路径 | 适用 |
| --- | --- | --- |
| `openai_chat` | `{api_url}/chat/completions` | OpenAI / OpenRouter / DeepSeek / vLLM / Ollama 等绝大多数网关 |
| `openai_responses` | `{api_url}/responses` | OpenAI 新接口 |
| `anthropic_messages` | `{api_url}/v1/messages` | Claude 原生 |

三者默认均为空,必须显式选择;`custom_headers`、`extra_body`、超时/重试/限流、
图片规格(灰度、长边、DPI)都可配。

### 验证 YAML 配置的连通性

```bash
python3 entrypoints/ebook_metadata.py doctor \
    --config config/ai.yaml --env-file config/ai.secrets.env --probe
```

输出会报告 `reachable`、实际生效的 `structured_mode`、token 用量与延迟;
密钥缺失/端点错误/模型不存在会给出对应错误码(`ai_auth_failed` / `ai_unconfigured`)。

### 使用 YAML 抽取元数据

```bash
python3 entrypoints/ebook_metadata.py metadata --root ./pdfs \
    --config config/ai.yaml --env-file config/ai.secrets.env --limit 2

python3 entrypoints/ebook_metadata.py metadata --root ./pdfs --no-ai   # 只走本地
```

### 省钱与防幻觉的两道设计

**先本地后 AI**。先读已有文本层，用正则抽取 ISBN、CIP 和中图分类号。启用模型时，文本稀少的页面可单独请求 OCR，默认最多 6 页。结构化字段识别另选版权页、CIP 页或书名页，默认每本最多 4 页。可以分别用 `--max-ocr-pages 0` 或 `--max-ai-pages 0` 关闭对应任务。

**证据回验**:模型每个字段必须给 `evidence.quote`(逐字取自该页),程序回到该页文本
核对,核不上就丢弃并记入 `rejected_evidence`;模型给的 ISBN 还要再过校验位。
实测(本地假端点注入幻觉)结果:编造的书名、幽灵作者、校验位错误的 ISBN 全部被拦下,
书名回落到 PDF Info 的低可信候选,并标记 `needs_review`。

## 分类规则概览

形态与文本层是**独立维度**（需求 2.2）：扫描件可以有 OCR 文本层，原生件也可能文本不可用。

页级规则 `CLS-P0…P5`：整页图像无文本 → `image_only`；整页图像有文本 → `image_with_text`
（疑似 OCR 层）；非整页图像且文本面积达标且非乱码 → `text_native`；无文本无图像 →
`blank`（不计入分母）；其余 → `mixed_page`。

书级规则 `CLS-D0…D6`：先把首/末页中的整页图像作为**封面/封底**移出分母（`CLS-D0`，
真实语料校准所得——否则带图封面会把正常原生书拖成「弱主导」），再按扫描/原生占比
≥0.90 判主导；两者均 ≥0.15 判 `mixed_pdf`；仅弱主导（0.60–0.90）给低置信度结论并
强制复核；无主导或有效样本 <3 → `unknown_pdf` 且置信度为 `null`（绝不猜测）。

文本层规则 `CLS-T0…T9`：主导侧 ≥0.90 才判 `native`/`ocr`；任一侧未达 0.15 时判
`mixed` 并标 `sparse-text`（不能用一两页代表全书）；乱码占比高 → `unusable`；
权限禁止提取文本 → 页面记为不可读、文本层 `unknown`（不写「无文本」）。

清晰度只对扫描页评估，DPI 由 CropBox 物理尺寸推得；拿不到可信物理尺寸时
`dpi_estimate = null`，不编造（需求 6.6）。

## 硬约束

* **G-01 源文件只读**：全流程不写、不移动、不重命名源 PDF；`ARCH-01` 在适配器层
  禁止任何以源路径为目标的写操作，测试 `test_source_files_are_never_modified` /
  `test_source_corpus_is_untouched` 以 hash + mtime 双重校验。
* **G-03 三态语义**：未知一律 `null`，不用 `false`/`0`/`"unknown"` 冒充结论。
* **ARCH-06 页码 1-based**：交换层/报告/日志统一 1-based，库内部 0-based 只出现在
  适配器内并显式转换（依据 PyMuPDF 文档 R2）。
* **G-08 单本失败不拖垮批次**：每个文件在独立子进程中处理，崩溃/超时转为结构化
  错误记录继续批次。

## 测试

```bash
python -m pip install -e '.[web]' 'pytest==8.3.4'
python3 -m pytest              # 全部测试，不请求远程模型
python3 -m pytest tests/unit   # 纯领域层，不需要 PyMuPDF 样本
python3 -m pytest tests/metrics # 真实语料交叉校验（./pdfs 不存在则跳过）
```

分层：`tests/unit`（规则与算法）、`tests/integration`（适配器 + 合成样本）、
`tests/e2e`（CLI、产物、退出码、确定性）、`tests/metrics`（真实语料独立复核）。
合成样本由 `tests/fixtures/build.py` 生成，覆盖原生/扫描/OCR 层/混合/空白/低分辨率/
加密/权限受限/损坏/仅页面链接等边界。

## 已知限制

* 分类基于抽样（首 3 页 + 末 2 页 + 均匀 24 页），不是全书统计；页数极少或
  内容高度不均的书可能落入 `unknown_pdf`/弱主导并要求复核（这是设计取向：宁可
  标注不确定，不做高置信度误判）。
* 加密 PDF 若禁止提取文本，则不对文本层下结论（记 `restricted_permissions`）。
* PyMuPDF 陷阱：`Document.needs_pass` 会以空口令重新认证，从而废掉已认证文档的
  解密密钥。适配器只在打开时读取一次并缓存；回归测试
  `tests/integration/test_encrypted_store_regression.py` 固定了这一行为。
* 建档命令行还不支持 EPUB/TXT 输入、图片目录自动发现、Tesseract OCR 和联网书目补全。Web 转换对图片 ZIP、书签和 EPUB 导出的支持范围见[转换设计](docs/web-conversion.md)。
