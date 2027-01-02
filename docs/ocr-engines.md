# ebkit Web 的 OCR 引擎选择与校订设计

本文面向工作台用户、部署人员和维护者。范围包括 Web 上传、重试、本地重排、校订取字、引擎测试、智能混合识别、本地短暂占用与报告字段。命令行书目建档保留原有配置和任务路由。公式识别仍使用 Pix2Text-MFR，版面引擎和目录决策分别设置。

## 1. 选择合适的引擎

打开[本机工作台](http://127.0.0.1:8765/)，进入 **模型设置 → 文字识别 · OCR**。新安装默认选择 RapidOCR，当前 Web 依赖为 `rapidocr-onnxruntime 1.4.4`，使用 PP-OCRv4 检测与识别模型。升级前已开启远程识图的工作台保留原网关和模型。首页会显示当前 OCR 选择以及是否启用了远程目录决策。

| 引擎 | 建议用途 | 在本机运行的部分 | 需要注意 |
| --- | --- | --- | --- |
| RapidOCR | 中英文扫描书、大批量初稿 | ONNX Runtime 检测并转录文字行 | 随 Web 依赖安装，不需要密钥。相似字符和细小文字需抽查 |
| 智能混合 | 想少手动挑页，又希望在难识别处借助专用模型 | 先用 RapidOCR 取行框和置信度；仅低置信度或异常文字时调用已安装的专用模型 | 需至少安装一款专用模型才有升级效果；没有时只用 RapidOCR 并在报告中说明。只在本机运行，不会外发远程 |
| GLM-OCR | 尝试改善难识别文字、按框重读 | Q8_0 模型和视觉投影，共约 1.43 GB | 全书处理会额外用 RapidOCR 定位。整页处理慢于默认引擎 |
| DeepSeek-OCR 2 | 对照另一款模型、校订疑难页面 | Q4_K_M 模型与 Q8_0 视觉投影，共约 2.46 GB | 采用第二代模型。输出有时含 Markdown，特殊格式需核对 |
| 远程多模态 LLM | 使用自有视觉网关 | 本机渲染、检查返回行框和写入成品 | 需 OpenAI Chat 兼容的图片输入和 JSON 行坐标输出。可能按调用量计费 |

工作台内置两个专用模型的适配器、提示词和版本清单。权重与原生运行程序单独安装，不随 Python 安装包发布。表中大小为两个 GGUF 文件的合计大小，运行时另需内存，当前实现用 CPU 推理。

1. 展开“本机引擎状态与安装”。未安装的本机选项会禁用。文件就绪只表明组件具备基本运行条件。
2. 点“测试 OCR”。本地引擎在本机识别合成的 `BOOK 782` 图片。远程引擎向当前输入的网关发送合成图，还会检验坐标。测试禁用回退，不会保存设置或更改任务。匹配 `782` 只验证调用路径。
3. 勾选“识别失败时改用本机 RapidOCR”可优先完成整本书。需要严格确认所选引擎工作时，可关闭整页回退，先试一两页。关闭该开关后，本机专用模型失败会中止任务并指出页码与原因；关闭该开关仍会保留未匹配行的本机识别结果。**本机短暂占用（默认最多等待 20 秒）或单页超时只影响该页**，下一页会重新尝试原引擎；模型/运行程序缺失或权重损坏等永久故障且开启回退时，本书余下页改用 RapidOCR；远程调用失败会停止本书后续外发。
4. 点“保存设置”。加入队列的任务继续使用提交时的配置。之后上传及普通重试使用最新设置，已完成版本不会自动重写。**选中远程并保存后，上传及普通重试会自动发送需要 OCR 的整页 JPEG，不再逐页询问。**

选择“智能混合”时只在本机运行：RapidOCR 先识字，只有低置信度或异常字符才升级到已安装的专用模型（优先 GLM-OCR，其次 DeepSeek-OCR 2）；没有可用专用模型时只使用 RapidOCR 并在报告与警告中说明。它不会因为工作台启用了远程识图而发送页面。

**完全离线处理**需要选本机 OCR（RapidOCR、智能混合或已安装的专用模型），同时关闭目录决策。目录决策若开启，仍可能独立发送候选标题、层级和物理页码。“本地重排”及其重试都会强制去掉两路远程配置。重排读取已生成的 PDF，其可用文字层会被复用。要对原始无文字扫描件换引擎重识别，应重新上传原始文件。要修正局部错误，直接按框取字即可。

## 2. 识别流程与坐标

```mermaid
flowchart TD
  P[PDF 或图片 ZIP] --> T{现有文字是否可用}
  T -->|可用| N[保留原生文字和位置]
  T -->|缺失或异常| E{任务提交时的 OCR 选择}
  E -->|RapidOCR| A[本机逐行文字与坐标]
  E -->|智能混合| H[RapidOCR 取行框与置信度]
  H -->|高置信且无异常| A
  H -->|低置信度或异常字符| Q{已安装可用专用模型？}
  Q -->|否| A2[保留 RapidOCR 并在报告说明]
  Q -->|是| B2[本机专用模型转录整页]
  B2 -->|失败或对齐不可靠| F
  B2 --> C2[保守合并：仅替换低分/异常行，保留高可信与数字]
  E -->|两种专用模型| B[本机转录整页并用 RapidOCR 定位]
  B --> C[按阅读顺序匹配并保留未匹配行]
  E -->|远程多模态| D[校验 JSON 文本与坐标]
  B -->|推理失败| F{允许回退}
  C -->|无可靠匹配| F
  D -->|错误或空结果| F
  F -->|是| A
  F -->|否| X[中止并给出原因]
  A --> O[排除与原生文字重叠的行]
  C -->|有匹配| O
  C2 --> O
  D -->|有效| O
  A2 --> O
  O --> W[写入不可见 PDF 文字层]
  W --> R[页面分析、目录、EPUB 与校订快照]
  N --> R
```

### 页面是否需要 OCR

先提取原生文字。没有文字、替换字符 `�` 超过原文的 10%，或去掉空白后不足 16 字符且最大图像面积超过页面的 55% 时，页面进入 OCR。旋转页面先统一显示方向。输入为长边最多 2000 像素的 JPEG。普通文字页不按整页重识别，已有错误但表面完整的文字层可能跳过此步骤。

输出行统一为 `text` 和 `box`，坐标以图像左上角为原点，顺序为左、上、右、下，宽和高分别归一化到 0～1000。写入时按页面实际尺寸换算。若新行与可用原生文字相交面积超过较小框的 45%，跳过重复行。原图保留，文字以不可见模式写入 PDF。EPUB 使用同一批行做版面和语义重建。

### 专用模型如何写入可搜索 PDF

本机 GLM-OCR 使用 `Text Recognition:`，DeepSeek-OCR 2 使用 `Free OCR.`。这些模式返回文字或 Markdown，不能直接提供逐行坐标。全页先以 RapidOCR 的行框和识别文字为基准，置信度低于 0.50 的行不参与定位。无可靠行框时跳过专用推理，保留页图并在报告中注明。不会将整页文字挤进单个虚构框。

- 清除可辨认的 Markdown 展示标记，忽略代码围栏及无内容的分隔行。仅将规范化结果用于比对，输出采用清理后的模型行。
- 按顺序匹配，单行优先接受规范化后相同的内容。长行允许少量差异，编辑距离最多为两行较长者字符数的 10%，向下取整。数字串及正负号、百分号等常见符号必须通过额外检查。允许原行中夹在拉丁字母间的 `0` 与 `o` 发生有限混淆，例如 `B00k782` 与 `Book 782`。这仍可能误判产品编号。
- 模型换行与原始行框不一致时，最多合并 8 条连续记录，规范化文本必须一致。拆到多个行框时还需要满足几何邻近条件。每个行框只使用一次，按页独立计算。相邻双栏、重复行仍有误配风险，建议重点核对。
- 单页超过 600 个行框、900 条有效模型行、60,000 个模型字符，或匹配计算超过预算时，按无法对齐处理。未能定位的新内容不自动写入，可用手动补框取回。

直接选择 GLM-OCR 或 DeepSeek-OCR 2 时，整页识别也会执行下方的对齐和改字检查。匹配不足一半时，允许回退就保留基础文字，禁止回退就停止并提示页码。即使其余行匹配，数字、运算符或单位有冲突的行也会保留基础文字，可靠定位的候选可在逐行校验中核对。基础行缺少分数时，常规文字分歧标为 `unscored_diff`。未匹配的行和未定位的转录也会提示复核。

首页“转换详情”和报告 `ocr_summary.alignment` 记录参与对齐的基础行数、匹配行数及自动改字行数。`matched_lines` 包含两种引擎输出一致的行。金额、页码、公式、专名和编号应优先人工核对。此次策略更新后，旧版智能混合与本机专用 OCR 检查点会在下次转换时重算，已生成的书籍和校订稿保持原样。

### 智能混合如何升级与保守合并

“智能混合”只在本机工作，整书、手动选区和自动取字使用同一套策略（常量与入口在 `ebkit.conversion.ocr`）：

1. 扫描页先用 RapidOCR 取行框、文字与置信度。全页检测中分数低于 0.50 的非空行以 `weak_detection` 保留在校验窗口，不自动写入正文或 PDF。
2. 行分数或可见字符分数低于 0.80、存在替换字符、私用区字符、控制字符、空框等异常时，会考虑升级。至少要有一行规范化后达到 4 个字符，只有一两个字符的选区不会调用专用模型。高分行中的低分字符可以触发复核，不能单独授权自动改字。
3. 没有低置信度或异常字符的页面直接沿用 RapidOCR，不启动专用模型，也不增加耗时。专用引擎由 `ocr.hybrid_engine()` 选择：优先 GLM-OCR（更小），其次 DeepSeek-OCR 2；要求 RapidOCR 可用、llama.cpp 运行程序通过校验且该模型的权重文件完整。高置信度页面的跳过不会阻止同一本书中后续低置信度页面升级。
4. 需要升级但本机没有可用专用模型时，保留 RapidOCR 基础结果并记录 `hybrid_outcome: "no_specialist"`，在任务警告和选区 `warning` 中说明；这不视为错误。安装专用模型后，缓存键随 `hybrid_engine()` 的结果变化而重算。
5. 专用模型转录整页后仍用 RapidOCR 行框定位。若匹配行数为 0 或不足基础行数的一半，视为无法可靠对齐。保留全部基础文字，记录对应冲突或 `unreliable_alignment`。
6. 对齐可靠时逐行比较，**始终保留原行框**。只有基础行本身低置信或含异常字符，且专用文字不改变数字、单位或运算符、也不引入新的异常字符时，才采用专用文字。以下差异一律保留基础文字并记入不确定项：
   - `high_confidence_diff`：专用模型改动了高可信且无异常字符的行（“保留高可信文字”）。
   - `digit_conflict` 表示数字、中文数词或运算符不一致。只允许拉丁词内有限的 `0`/`o` 纠正，例如 `B00k782`→`Book 782`。`A0B`→`AOB`、`782`→`783`、`!=`→`=`、`→` 变为 `←` 等均拒绝。
   - `unit_conflict` 表示检测到计量单位或币种变化，例如 `10 毫克` 与 `10 千克`、`mW` 与 `MW`、`10 mg per mL` 与 `10 mg per L`。规则覆盖常用单位，生僻符号和上下文仍需人工检查。
   - `unmatched` 表示可疑行未能与候选可靠匹配。
   - `suspicious_candidate`：专用候选引入了异常字符。

混合页仅在实际采纳至少一行专用文字时将 `engine` 标为专用引擎。`matched_lines` 是可靠匹配的行数，`upgraded` 表示是否采纳过候选。新报告完整保存 `uncertain_items`，不再截断至 20 项。旧报告只剩部分明细时，质量检查另列未展开数量。

`alignment_status` 区分完全一致 `exact`、有安全改字 `corrected`、部分匹配 `partial`、拒绝风险差异 `conflict`、无法可靠对齐 `unreliable`。缺行、多余转录或存在风险差异时不会报告一致。框选复用相同策略，`needs_review` 为真时自动取字保留原内容供人工选择。

该模式不会自动外发：即使工作台启用了远程识图或目录决策，混合模式也不会调用远程 OCR；目录决策仍按独立配置生效。选区按框取字或自动 OCR 使用同一策略，返回实际 `engine`（`rapidocr` 或专用 ID）、`requested: "hybrid"`、`upgraded` 与 `reason`；无专用模型、回退或存在风险差异时在 `warning` 中提示。检查点按实际可用模型和 `HYBRID_POLICY_VERSION` 区分；本页回退或专用模型被停用时不写入 OCR 检查点，下次任务会重新尝试升级。

### 页面识别证据与校订版本

第 2 版页面快照包含 `geometry`、`blocks`、`lines` 和行内资源。页、行及字符框使用页面显示方向的千分比，表格的 `grid.x`、`grid.y` 则相对于表格框。每个识别行有稳定的页内标识，可关联 `block_id`。`text` 是初次转换采用的文字，`original_text` 保留基础识别。可用时另存 `candidate`、`candidate_engine`、`characters` 和 `flags`。基础模型的字符框是估算位置，无法匹配时不给出坐标。原生 PDF 缺少 OCR 分数时按未知处理。

原始证据存于本机任务。浏览器提交内容块及当前页 `line_reviews`，由服务端对照原快照验证行标识。复核标记可为 `confirmed`、`corrected`、`ignored`，缺省表示待处理。版本历史分别记录文字和复核状态，旧快照无识别行时继续支持块级编辑。[逐行操作](web-conversion.md#逐行校验)

### 校订选区

选中识别框后点“按框取字”或“提取文字”。“读取文字层”只读本机 PDF。新建文字框先读 PDF，未取到字时按设置启动本机 OCR。选区 OCR 使用同一套已安装引擎，用户给出的框就是位置，专用模型可以直接返回转录结果，无需整页行匹配。预览可能保留 Markdown，核对后再点应用。修改、保存和导出仍遵循校订版本规则。

移动、缩放、重画或更改区域类型后，校订器按每个框最后一次变更计时，默认等待 2 秒再识别。可在“自动 OCR”中单独设定本机引擎和等待时间。自动请求仅使用本机引擎，工作台选择远程时默认用 RapidOCR，选择智能混合时沿用智能混合。只有未手改的空白文字框可自动填入无警告、无需复核的结果。已有文字和图表仅显示候选，保存或导出也不会自动采用。详见[调整后自动识别](web-conversion.md#调整后自动识别)。

全书使用远程 OCR 时，校订弹窗仍默认选 RapidOCR。只有已启用远程 OCR 才显示远程选项。每次点击“远程 OCR”需再次确认目的地址、模型和计费风险。确认后仅发送本次裁片，不附带原始文件、页外图像或其他段落。切换设置、取消确认或关闭预览都不会自动重发。校订导出不重新调用远程 OCR。

## 3. 安装与校验

在项目根目录激活运行工作台的 Python 环境。Linux x86-64 可直接安装固定版本运行包。默认下载权重的来源为 Hugging Face。下面的命令使用经校验的 ModelScope 镜像，可只安装其中一款模型。

```bash
python -m pip install -e '.[web]'
ebkit-ocr runtime
ebkit-ocr install glm-ocr --endpoint https://modelscope.cn
ebkit-ocr install deepseek-ocr-2 --endpoint https://modelscope.cn
ebkit-ocr status
ebkit-web --port 8765
```

在同一数据目录只运行一个工作台。升级 Python 后台后应先停旧服务，再执行启动命令。仅安装权重后刷新页面即可。默认使用启动目录下 `.ebkit-web/models/ocr`。自定义路径时请在安装和启动前设置相同的 `EBKIT_OCR_DIR`，它独立于服务的 `--data-dir`。

离线部署先在联网主机准备以下文件，再拷贝至可信目录。可以使用自己的 `llama-mtmd-cli`，通过 `EBKIT_MTMD_CLI` 指向其绝对路径。该路径由部署人员控制，网页无法提交可执行路径。其他操作系统需自行提供兼容运行程序，本次验证范围为 Linux x86-64。

| 组件 | 版本和文件 | 上游 |
| --- | --- | --- |
| llama.cpp | `b13800`，`llama-b13800-bin-ubuntu-x64.tar.gz` | [官方发布](https://github.com/ggml-org/llama.cpp/releases/tag/b13800) |
| GLM-OCR | `GLM-OCR-Q8_0.gguf`、`mmproj-GLM-OCR-Q8_0.gguf` | [原模型](https://huggingface.co/zai-org/GLM-OCR) · [固定 GGUF 版本](https://huggingface.co/ggml-org/GLM-OCR-GGUF/tree/65a42de1148dbed2297e922b5dbc7d9b70c36578) · [镜像](https://modelscope.cn/models/ggml-org/GLM-OCR-GGUF) |
| DeepSeek-OCR 2 | `deepseek-ocr-2-Q4_K_M.gguf`、`mmproj-deepseek-ocr-2-q8_0.gguf` | [原模型](https://huggingface.co/deepseek-ai/DeepSeek-OCR-2) · [社区量化版本](https://huggingface.co/sabafallah/DeepSeek-OCR-2-GGUF/tree/d08e5af400c64fa8a9b89b04ba373b600b02e05d) · [镜像](https://modelscope.cn/models/42ailab/DeepSeek-OCR-2-GGUF) |

```bash
ebkit-ocr runtime --archive ./offline/llama-b13800-bin-ubuntu-x64.tar.gz
ebkit-ocr install glm-ocr --source ./offline
ebkit-ocr install deepseek-ocr-2 --source ./offline
ebkit-ocr status
```

安装程序按固定大小和 SHA-256 校验权重对，下载中断可重复执行安装命令。未验证文件保留为 `.partial`，不会用于推理。使用固定运行包时校验压缩包和入口程序。运行 `status` 可完整检查权重摘要。Web 列表仅快速查看文件和运行条件，首次推理时再次校验所选权重。模型许可分别见上游 GLM-OCR 的 MIT 与 DeepSeek-OCR 2 的 Apache-2.0 条款，分发量化文件时另须核对对应仓库声明。

两个专用模型默认各自通过本地短进程执行。每次处理一张图，最多 6 个 CPU 线程、4096 上下文、1800 个生成 token、120 秒推理时间。使用离线参数，转换不访问模型下载站点。长扫描件建议先测代表页，模型启动、内存、字符密度和版面复杂度均会影响耗时。长页有输出不完整的可能。

### 占用、超时与资源释放

POSIX 上同一 llama.cpp 运行程序同时只允许一个专用推理进程工作，避免并发加载两个大型模型。其他请求（整书页、手动选区、自动 OCR、测试按钮）先在 `EBKIT_OCR_LOCK_WAIT` 内等待，默认 20 秒；设为 `0` 表示立即失败。等待结束仍忙或单页推理超过 120 秒时，按“本机短暂占用”处理：

- 允许回退时只影响该页：保留/改用 RapidOCR 基础结果，本页 `fallback` 为真，**下一页重新尝试原引擎**；不会停用本书后续页。
- 关闭回退时任务中止，错误信息指出失败页码、引擎与原因，例如 `第 3 页 GLM-OCR 失败，未允许回退。本机专用 OCR 正在处理其他请求，请稍后重试`。
- 模型或运行程序缺失、权重 SHA-256 校验损坏、非超时的子进程失败和空/非法输出属于永久或结果类错误：允许回退时本书余下页改用 RapidOCR（空输出在混合模式中只视为该页结果未采用，下一页仍重试）；远程调用失败则始终停止本书后续外发，避免重复请求。
- 每次处理一张图的推理进程在超时或取消后被回收。整书转换用 `contextlib.closing(reader)` 管理 `ocr.Reader`：`Reader.close()` 幂等，释放已创建的本地转录器（若支持 `close()`，例如可选常驻推理进程）并置空；测试按钮与选区也复用同一资源限制。

可选常驻推理默认关闭。在模型设置里勾选“内存充足时，在本书内复用专用模型”即可启用。尚未明确保存开关时使用 `EBKIT_OCR_RESIDENT` 环境偏好，设为 `1` 表示启用。缺少可用运行程序或内存不足时逐页加载。安装和资源要求见[常驻推理说明](resident.md)。

## 4. Web 接口契约

接口仅用于可信单用户本机环境。修改请求带 `X-Ebkit: 1`，JSON 请求使用 `Content-Type: application/json`。保存设置、测试、上传及普通重试还须携带 `X-Ebkit-Settings`，值为最近一次读取的 `revision`。版本过期返回 409，客户端刷新配置并重新确认，不自动重试付费请求。

| 路径 | 用途 |
| --- | --- |
| `GET /api/settings` | 返回 `revision`、`ocr.engine`、`ocr.fallback`、`ocr.engines`、`vision`、`decision` 和 `layout`。引擎项包含 `id`、`name`、`available`、`detail` 和 `install`；其中 `hybrid` 项表示本机混合，`available` 取决于 RapidOCR，`detail` 会说明当前自动选中的专用模型或“未安装可用的专用模型”。远程项表示可配置，连接是否成功需实测 |
| `PUT /api/settings` | 部分更新 OCR、版面或目录决策。`ocr.resident` 可显式提交布尔值覆盖环境偏好，`ocr.server_available` 仅用于读取状态。新版本号随成功保存返回。缺失依赖、未知引擎、设置冲突返回 400 |
| `POST /api/test/ocr` | 指定 `engine`，远程测试还可附带未保存的 `vision`。成功返回 `ok` 和 `message`，不改变已保存设置。`hybrid` 在合成图上验证 `782` 并说明实际使用的引擎 |
| `POST /api/jobs` | 原有文件上传协议不变，服务端创建不可由后续修改影响的配置快照 |
| `POST /api/jobs/{id}/retry` | 继续中断或失败任务，复用可用的检查点。需要远程服务时，确认后携带 `X-Ebkit-Confirm-Remote: 1` |
| `POST /api/jobs/{id}/incremental` | 从原始上传创建新任务。请求包含 `pages` 字符串，如 `2, 5-8`，留空自动复用。涉及远程服务时需在用户确认后附上 `confirm_remote: true`。同时检查 `X-Ebkit-Settings` |
| `POST /api/jobs/{id}/reflow` | 强制本机重排。若全书配置为远程，此处使用 RapidOCR。选中本机专用模型时保留该选择 |
| `POST /api/jobs/{id}/proof/pages/{n}/extract` | 读取文字层或预览选区 OCR。页码从 1 开始，返回 `text`、`mode`，OCR 另含实际 `engine`、`requested` 和可选 `warning`；混合模式另有 `upgraded`、`reason`，以及可选的 `local_path`/`local_notice`。取字不会写入草稿 |

**保存本地选择**时可只提交 OCR 对象。引擎 ID 为 `rapidocr`、`hybrid`、`glm-ocr`、`deepseek-ocr-2`、`remote`。默认允许回退。

```json
{"ocr":{"engine":"glm-ocr","fallback":true}}
```

**智能混合**同样只提交 OCR 对象，只在本机运行，保存时不需要远程配置；若此前启用了远程识图，切换到混合会同时关闭远程识图开关（目录决策不受影响）。`fallback: false` 只约束“升级已触发但专用模型失败/结果不可用”的情况：此时中止并指出页码；没有安装专用模型不是错误，仍使用 RapidOCR 基础结果。查询设置时 `ocr.engines` 中 `hybrid.detail` 会说明当前自动选中的专用模型。

```json
{"ocr":{"engine":"hybrid","fallback":true}}
```

**远程设置示例**使用占位符，不要将真实密钥提交到代码仓库。`vision.enabled` 与 `ocr.engine` 必须一致。旧客户端只传 `vision.enabled` 仍可切换远程识图。两种开关冲突时拒绝整次更新。`decision` 单独保存，示例明确关闭目录决策。

```json
{
  "ocr": {"engine":"remote", "fallback":true},
  "vision": {"enabled":true, "api_url":"https://example.org/v1", "model":"your-vision-model", "api_key":"<your-key>"},
  "decision": {"enabled":false}
}
```

**远程网关协议**使用 `/chat/completions`、Bearer 密钥、`image_url` 的 JPEG data URI 与文字指令。请求禁止重定向。模型需在 `choices[0].message.content` 返回含 `lines` 的 JSON 对象。每行有非空单行 `text` 和严格有效的 `box`，最多 600 行，每行最多 2000 字符。仅返回自然语言、Markdown 或模型不支持视觉时，该远程协议无法建立文字层。示例内容如下。

```json
{"lines":[{"text":"Chapter 1","box":[68,45,421,98]}]}
```

**选区请求**以 `mode: "pdf"` 读取已有文字层，以 `mode: "ocr"` 重新识别。旧的 OCR 请求未传引擎时固定使用 RapidOCR。远程请求必须使用当前设置版本号，且 `confirm_remote` 必须为布尔值 `true`。服务端只从已保存配置取网关和凭据，不接受校订客户端覆盖发送目标。下面是请求结构，实际使用时将版本替换为读取结果。

```json
{"box":[80,120,900,240],"mode":"ocr","engine":"remote","revision":"<settings-revision>","confirm_remote":true}
```

远程服务使用 HTTPS，可信本机回环地址可以使用 HTTP。前端只获得 `key_set`，手工密钥保存在私有设置文件中，换地址后需重填。远程响应正文、密钥和本机文件路径不会成为 OCR 诊断。测试会产生一次真实网关请求，旧任务重试可能再次计费。

## 5. 失败、报告与验收

| 场景 | 行为 |
| --- | --- |
| 原生文字足够 | 跳过 OCR，任务可显示零次调用 |
| 没有本机行框 | 跳过专用整页转录，保留原图，可手动画框取字 |
| 专用结果部分匹配 | 匹配行采用模型文字，其余行沿用 RapidOCR。按专用引擎参与的一页统计 |
| 本机专用暂时占用（锁等待 20 秒后仍忙）或单页超时 | 开启回退则仅该页保留/改用 RapidOCR，下一页仍重试所选引擎；关闭时中止并指出页码与原因 |
| 模型/运行程序缺失、校验损坏或非超时永久推理失败 | 开启回退则本书余下页面改用 RapidOCR；关闭时中止并指出页码。不会从本机自动改为远程 |
| 远程返回空行数组、连接失败或协议错误 | 开启回退则该页起本书余下页面改用 RapidOCR，并停止后续外发；关闭时中止并提示页码 |
| 混合模式没有可用专用模型 | 保留 RapidOCR 基础结果，`hybrid_outcome: "no_specialist"`，警告一次；不报错 |
| 混合升级失败、空输出、无法对齐或对齐不可靠 | 保留 RapidOCR 基础结果并记录原因/不确定项；短暂占用、空输出、无法对齐时下一页仍重试；永久失败后本书余下页不再尝试专用模型。回退页不写检查点 |
| 混合结果出现高可信差异、数字冲突或异常候选 | 保留基础文字并写入 `uncertain_items`，交质量中心复核 |
| 选区失败 | 允许回退时展示实际引擎和警告。关闭回退时保留原预览，可换引擎再试。混合选区与整书用同一策略，并给出 `warning` 说明基础路径或保守保留 |

任务列表在尝试 OCR 后显示所选引擎、实际使用页数和回退情况。下载报告（任务 `output/report.json`）中的字段如下，旧任务缺少新字段时视为未知：

- `ocr_summary`：`engine`（请求的引擎）、`fallback`、`attempted`（仅本次真实尝试的页数，缓存命中不计）、`used`（按实际引擎统计 `lines>0` 的页，含缓存命中页）、`fallback_pages`、`cached_pages`、`low_confidence_threshold`（当前 0.80）、`low_confidence_pages`、`suspicious_pages`、`upgraded_pages`、`uncertain_pages`。仅混合模式另有 `hybrid` 对象：`policy`（`HYBRID_POLICY_VERSION`）、`specialist`（实际选中的专用模型 ID 或 `null`）、`upgraded_pages`、`reviewed_pages`、`skipped_pages`、`no_specialist_pages`、`disabled_pages`、`fallback_pages`、`low_confidence_pages`、`suspicious_pages`、`uncertain_pages`；其他引擎的 `hybrid` 为 `null`。
- `ocr_details` 按物理页记录请求与实际引擎、回退、基础行数、匹配行数、低分行数、最低行分数及异常行数。混合页的 `upgrade_reasons` 可含 `low_confidence`、`low_character`、`suspicious`。`hybrid_outcome` 区分采纳、复核、跳过、缺少专用模型、停用和回退。`reviewed` 仅表示已运行专用模型且没有采纳修改，请结合 `alignment_status` 判断是否一致。`uncertain_items` 仅含 `kind`、`index`、`box`、`confidence`。`exact_lines`、`rejected_lines`、`unmatched_lines`、`extra_lines` 和 `auto_corrected_lines` 分别记录一致、拒绝、未匹配、多余转录和自动修改数量。缓存命中页保留原事件，标记 `cached: true`、`attempted: false`。常驻推理还可能带 `local_path` 和 `local_notice`。
- `ocr_page_numbers` 只统计实际写入新文字层的页。`vision_calls`、`vision_attempted_pages` 和 `vision_page_numbers` 只涉及本次整书远程识图；混合模式恒为 0。单次测试和校订选区的调用单独发生，不计入原任务报告。
- 质量检查中心读取报告、原始页面快照与当前校订草稿，生成低分字符、异常行、回退和模型分歧等提示，检查过程不会调用远程或重新识别。

部署后先用三行中英文图片验证。对每个本机引擎运行合成图测试，切换引擎后保存并刷新。上传原始扫描图片 ZIP，检查报告中没有意外回退，再逐行核对 PDF、EPUB 和原图。另用输入含数字变化的样例确认不强行替换原数字。远程回归在本机回环服务器验证请求结构、密钥隔离、版本冲突和逐次确认，不需要真实网关或用户书籍。

```bash
python -m pip install -e '.[web,dev]'
python -m pytest tests/unit/test_ocr_alignment.py tests/integration/test_ocr_engines.py tests/integration/test_hybrid_ocr.py tests/e2e/test_ocr_web.py
python -m pip install playwright
python -m playwright install chromium  # 已配置 EBKIT_TEST_CHROMIUM 时可跳过这一行
python -m pytest tests/e2e/test_ocr_browser.py
```

`tests/integration/test_hybrid_ocr.py` 用内存替身覆盖混合阈值、高可信/数字保护、无专用模型、短暂占用与超时、严格模式、永久故障、远程不外发、选区、报告字段与检查点重试，不需要权重或真实模型。真实专用模型用例需要已安装权重和运行程序，锁被其他进程占用时严格模式用例可能因等待超时而失败，重跑即可；默认的整书混合升级用例也可在本机有可用模型时手动验证。浏览器用例必须安装 Python 包 `playwright`，另需 Playwright Chromium 或用 `EBKIT_TEST_CHROMIUM` 指定已有 Chromium 路径。缺少可选组件时相应测试跳过。合成样本只验证处理链路，不能代表所有语言、扫描质量和版式的识别准确率。
