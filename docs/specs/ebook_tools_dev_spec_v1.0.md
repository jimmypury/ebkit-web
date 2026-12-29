# 电子书元数据提取与扫描 PDF AI 书签工具——完整开发规格（Development Specification）

规格版本：DEV-SPEC v1.0
日期：2026-09-09
需求基线：`ebook_tools_requirements_v1.0.md`（v1.0，2026-09-08）
文档性质：可直接据此排期、编码、评审与验收的工程规格。本文件不代表代码已实现；所有阈值沿用需求基线的“建议初值”性质，须用实际藏书样本校准。

## 0. 本规格的使用方式

### 0.0 目录

| 章 | 内容 | 主要回答 |
| --- | --- | --- |
| 0 | 使用方式、术语、全局工程约束 `ARCH-01…10` | 不可协商的底线是什么 |
| 1 | 系统总体架构、分层、仓库结构、架构决策 | 代码怎么分层、为什么 |
| 2 | 领域数据模型（枚举、dataclass、派生字段） | 数据长什么样 |
| 3 | SQLite 完整 DDL、唯一约束与需求映射 | 怎么持久化、怎么保证唯一身份 |
| 4 | 端口与适配器（PDF/EPUB/TXT/图片/OCR/视觉/书目/基础设施） | 外部依赖如何隔离与降级 |
| 5 | 配置系统：合并、校验 `CFG-01…13`、阶段配置摘要 | 配置怎么加载、怎么拒绝错误配置 |
| 6 | 交换文件与 JSON Schema（`catalog/toc/page_map/review/summary/events`） | 文件产物的确切结构 |
| 7 | 流水线阶段 `S1…S12`、`B1…B10` 与编排 | 处理顺序、复用键、失败语义 |
| 8 | 算法规格 `ALG-01…18` | 关键判断怎么算 |
| 9 | 置信度存储、门槛、复核项生成、修订导入 | 分数与人工优先怎么落地 |
| 10 | 状态机、错误码表、日志/事件/进度、退出码 | 异常与可观测性 |
| 11 | PDF 读写细则、页码基数、坐标约定、Outline 写入 | 跳转正确性 |
| 12 | 并发模型、锁、事务边界 | 并行与一致性 |
| 13 | 增量复用、恢复、资源生命周期 | 重跑与迁移 |
| 14 | 性能与资源治理 | 内存、预算、超时 |
| 15 | 安全与数据保护 `SEC-01…10` | 解析安全、密钥、离线 |
| 16 | CLI 规格（两入口全部命令与参数） | 怎么用 |
| 17 | P1 能力的接口预留 | 首版留什么口子 |
| 18 | 测试规格、样本生成器、A-01…A-24 映射、指标口径 | 怎么证明做对了 |
| 19 | 交付物与 WBS 分期（P0-A/B/C/D、P1） | 怎么排期、每步完成判据 |
| 20 | 追溯矩阵（需求 → 实现 → 验证） | 条款有没有落地 |
| 21 | 假设、开放问题、已知限制 | 哪些还没定 |

### 0.1 与需求基线的关系

| 文档 | 回答的问题 | 变更权 |
| --- | --- | --- |
| `ebook_tools_requirements_v1.0.md` | 必须做什么、不许做什么、如何验收 | 需求方 |
| 本开发规格 | 如何分层、分模块、分阶段实现；接口、数据结构、算法、判据 | 开发方，需求条款不得被弱化 |

规则：

1. 本规格中的每个模块与接口都必须能回溯到需求编号（`G-xx / D-xx / M-xx / R1–R5 / A-01–A-24` 及章节号）。追溯矩阵见第 20 章。
2. 若实现方案与需求条款冲突，以需求条款为准；本规格需修订。
3. 本规格新增的标识符前缀：`ARCH-`（架构决策）、`MOD-`（模块）、`PORT-`（端口/适配器接口）、`ALG-`（算法）、`ERR-`（错误码）、`ST-`（状态机）、`T-`（测试项）、`WBS-`（任务）。

### 0.2 术语沿用

需求基线第 2.1 节全部术语在本规格中语义不变（本地资源、书目版本、纸面目录、内置导航目录、页面内目录链接、印刷页码、PDF 物理页码、编号域、映射段、锚点、派生产物）。本规格额外定义：

| 术语 | 定义 |
| --- | --- |
| 阶段（stage） | 流水线中可独立完成、独立记录状态、可独立恢复的处理单元，见第 7 章。 |
| 端口（port） | 领域层依赖的抽象接口（Python `Protocol`），不含任何第三方库类型。 |
| 适配器（adapter） | 端口的具体实现，允许依赖第三方库；可替换、可禁用。 |
| 幂等键（idempotency key） | 唯一确定“同一份工作产物”的键，重复执行必须命中已有结果而不新建记录。 |
| 证据引用（evidence_ref） | 指向页图、文字框、来源响应或人工事件的稳定字符串 ID，见 6.6。 |
| 保守合并（conservative merge） | 冲突时两值都保留、不自动择一、并置 `needs_review` 的合并策略。 |

### 0.3 全局工程约束（不可协商）

| 编号 | 约束 | 来源 |
| --- | --- | --- |
| ARCH-01 | 源电子书文件与源图片在任何代码路径中只能以只读模式打开；写操作一律指向输出目录或工作目录。禁止 `open(src, "r+"/"w"/"a")`、禁止 `incremental=True` 保存、禁止对源路径 `os.replace/unlink/rename/chmod/utime`。 | G-01 |
| ARCH-02 | 领域层（`core/`）不得 `import` 任何第三方 I/O 库（fitz、ebooklib、PIL、requests、yaml）。这些只允许出现在 `adapters/` 与 `infra/`。 | 可替换性、13.1 |
| ARCH-03 | 所有“未知”必须以 `None`/专用枚举表达，禁止用 `False`、`0`、`""`、`"unknown"` 字符串冒充确定结论。类型层用 `Optional[...]` + `Tristate`/枚举强制。 | G-03 |
| ARCH-04 | 任何自动写入的字段必须同时写入 `field_provenance` 记录（来源、证据、置信度、规则版本）。无 provenance 的字段写入视为缺陷。 | G-02、9.1 |
| ARCH-05 | 人工锁定（`locked=true` / `human_confirmed=true`）的字段与条目，自动流程只能读取与比较，不能覆盖。覆盖尝试必须转为冲突事件。 | G-06 |
| ARCH-06 | 交换层（JSON、CLI、报告、日志、数据库）所有 PDF 页码一律 1-based；库内部 0-based 索引只允许存在于适配器内部，并在适配器边界显式转换。 | 7.5、12.2、R2 |
| ARCH-07 | 单资源失败必须被捕获为结构化错误并继续批次；只有配置错误、存储不可用、用户中断可终止批次。 | G-08 |
| ARCH-08 | 网络书目查询与远程视觉模型是两个独立开关，任一关闭时其余流程必须可完整运行。`--offline` 同时关闭两者。 | G-07、11.2 |
| ARCH-09 | 外部数据（书目响应、模型输出、YAML、修订 JSON）只作为数据解析，永不 `eval/exec`，永不按其中的 URL/路径/动作执行跳转或下载。 | 13.3、7.5 |
| ARCH-10 | 所有随机性必须可控：排序稳定、字典键有序、hash 序列化版本化，同缓存输入产生逐字节相同的 JSON 输出（时间戳与 run_id 除外，且集中在可屏蔽字段集内）。 | 13.3、10.1 |

## 1. 系统总体架构

### 1.1 分层

```
┌──────────────────────────────────────────────────────────────────────┐
│ 入口层 entrypoints/                                                  │
│   ebook_metadata.py            pdf_ai_bookmarks.py                   │
│   （argparse 解析 → 构造 AppContext → 调用用例 → 映射退出码）        │
├──────────────────────────────────────────────────────────────────────┤
│ 应用层 app/  （用例编排 = Use Cases）                                │
│   ScanCatalogUseCase   ResumeUseCase   ReviewExportUseCase           │
│   ReviewImportUseCase  AnalyzeBookmarksUseCase  ApplyBookmarksUseCase│
│   RunBookmarksUseCase  BatchBookmarksUseCase   MergeImagesUseCase(P1)│
│   —— 负责：阶段调度、检查点、预算、锁、事务边界、事件发射            │
├──────────────────────────────────────────────────────────────────────┤
│ 领域层 core/  （纯 Python，无第三方 I/O）                            │
│   identity/  discovery/  classify/  metadata/  matching/             │
│   toc/       paging/     mapping/   confidence/  review/  policy/    │
│   —— 负责：数据模型、规则、评分、映射代数、状态机、冲突判定          │
├──────────────────────────────────────────────────────────────────────┤
│ 端口层 ports/ （Protocol 定义，领域与应用共同依赖）                  │
│   PdfReader PdfWriter EpubReader TxtReader ImageReader               │
│   OcrEngine VisionModel BibProvider HttpClient                       │
│   Repository UnitOfWork BlobCache Clock ProgressSink EventSink       │
├──────────────────────────────────────────────────────────────────────┤
│ 适配层 adapters/                                                     │
│   pdf_pymupdf/ pdf_pikepdf(可选)/ epub_ebooklib/ txt_std/ img_pillow/│
│   ocr_tesseract/ vision_openai_compat/ vision_local/                 │
│   bib_google_books/ bib_open_library/ bib_local_table/               │
├──────────────────────────────────────────────────────────────────────┤
│ 基础设施 infra/                                                      │
│   sqlite_repo/ migrations/ json_export/ cache_fs/ locks/ logging/    │
│   config/ paths/ hashing/ tempio/ ratelimit/ budget/                 │
└──────────────────────────────────────────────────────────────────────┘
```

### 1.2 两个入口的边界（G-07、1.1 节）

| 事项 | `ebook_metadata.py` | `pdf_ai_bookmarks.py` |
| --- | --- | --- |
| 必需依赖 | Python 标准库 + PyMuPDF + ebooklib + Pillow | Python 标准库 + PyMuPDF + Pillow |
| 可选依赖 | OCR 引擎、视觉模型、HTTP 书目源 | OCR 引擎、视觉模型 |
| 数据库 | 必需（`catalog.sqlite` 为其权威存储） | 可选；`analyze/apply/run` 单文件模式不得要求数据库；`batch` 才读库并回写 |
| 网络 | 可选（书目补全） | 仅远程视觉模型可选，禁止书目查询 |
| 失败耦合 | 不得因书签未生成而失败 | 不得因元数据缺失而失败 |

共享模块（`core/ ports/ adapters/ infra/`）以同一个 Python 包 `ebooklib_kit`（内部名，避免与 `ebooklib` 冲突：包名定为 `ebkit`）交付，两入口均从其导入。禁止两份重复实现（16.1.1）。

### 1.3 关键架构决策与理由

| 编号 | 决策 | 理由 | 备选与放弃原因 |
| --- | --- | --- | --- |
| ARCH-D1 | 端口/适配器（六边形）分层 | OCR 引擎、视觉模型、书目源、PDF 后端均要求可替换、可禁用、可降级（6.3、6.5、13.1） | 直接调用库：无法满足“缺失时降级不阻塞”和单元测试可测性 |
| ARCH-D2 | 阶段化流水线 + 阶段级检查点（`jobs/job_steps`） | 10.4 要求按阶段复用与恢复、单阶段强制重跑 | 整本书粒度重跑：违反 10.4“仅重试失败项/仅刷新网络” |
| ARCH-D3 | 解析并行、数据库单写者 | 10.1 要求并行解析与受控写入分离、处理锁等待 | 多进程直写 SQLite：锁竞争与半写风险 |
| ARCH-D4 | PDF 写入端口默认 PyMuPDF 适配器；`pdf_pikepdf` 作为可选“结构保持优先”后端，二者通过同一套内容保持验证（ALG-16） | 需求 13.1 指定 PyMuPDF；但 10.3.2/10.3.4（保留加密策略、批注、附件）在个别文件上 PyMuPDF 可能无法保证，此时按 10.3.4 必须拒绝生成而不是静默降级；可选后端提供合法出路 | 只用一个后端：遇到无法保持属性的文件只能拒绝，功能覆盖下降。默认行为不变，需显式配置启用备用后端 |
| ARCH-D5 | 置信度为多维向量 + 显式规则链，不做单一平均分 | 9.1 明确禁止平均分掩盖低分 | 单一分数：不可解释、无法按环节设门槛 |
| ARCH-D6 | 页码映射用「编号域 → 段 → 锚点/观察」三级模型，禁止全书字典与全书单 offset | 8.1、8.3 硬性要求 | 全书 offset：A-13 必然失败 |
| ARCH-D7 | 所有产物先写同文件系统临时文件，校验后以 `os.link`/`os.replace` 到不存在的目标名提交 | 10.3.8、10.4、A-20 | 直接写目标路径：中断即产生半成品 |
| ARCH-D8 | 内容身份序列化格式独立版本化（`IDSPEC v1`） | 4.4 要求“版本化、无歧义序列化” | 隐式 `repr()`：跨版本 ID 漂移，A-02/A-03 失败 |

### 1.4 仓库结构

```
ebook-tools/
├── pyproject.toml                 # 打包、可选依赖组 [ocr] [vision] [bib] [pikepdf] [dev]
├── requirements.lock              # 锁定版本（pip-compile 产物，含 hash）
├── README.md
├── docs/
│   ├── requirements_v1.0.md       # 需求基线副本（只读）
│   ├── dev_spec_v1.0.md           # 本文件
│   ├── manual/                    # 16.1.6 使用手册（8 篇）
│   ├── install_ocr.md             # Tesseract 引擎 + 语言包（13.1）
│   └── decisions/ADR-0001..N.md
├── schemas/                       # 16.1.4 JSON Schema（Draft 2020-12）
│   ├── config.schema.json
│   ├── catalog.schema.json
│   ├── resource.schema.json
│   ├── toc.schema.json
│   ├── page_map.schema.json
│   ├── manifest.schema.json
│   ├── review.schema.json
│   ├── summary.schema.json
│   ├── events.schema.json
│   └── vision_output.schema.json
├── src/ebkit/
│   ├── __init__.py                # __version__, SCHEMA_VERSION, IDSPEC_VERSION
│   ├── core/
│   │   ├── models/                # dataclass：Resource, BookMeta, TocEntry, PageObservation...
│   │   ├── enums.py               # 所有枚举（含 Tristate）
│   │   ├── identity/              # 内容身份、序列化、路径规范化
│   │   ├── discovery/             # 遍历规划、图片书册判定、page_manifest
│   │   ├── classify/              # book_type / content_origin / text_layer_status
│   │   ├── metadata/              # 规范化、ISBN/CIP、日期、价格、语言
│   │   ├── matching/              # 网络候选评分、硬冲突、字段合并
│   │   ├── toc/                   # 目录页评分、条目结构化、层级
│   │   ├── paging/                # 页码标号解析、编号域推断
│   │   ├── mapping/              # 段构建、目标解析、异常检测
│   │   ├── confidence/            # 评分器与门槛（含 scoring_version）
│   │   ├── review/                # 复核项生成、修订应用与冲突
│   │   ├── policy/                # 状态机、可写入判定、跳过判定
│   │   └── errors.py              # 错误码枚举与可恢复性
│   ├── ports/
│   ├── adapters/
│   ├── infra/
│   └── app/
├── entrypoints/
│   ├── ebook_metadata.py
│   └── pdf_ai_bookmarks.py
├── config/
│   ├── default.yaml               # 11.2 完整默认配置
│   ├── samples/book_zh.yaml       # 16.1.3 中文书单书适配
│   └── samples/book_en.yaml
└── tests/
    ├── unit/  integration/  e2e/
    ├── fixtures/                  # 合成样本生成器（18.3）
    ├── acceptance/                # A-01..A-24 用例与期望
    └── metrics/                   # 15.3 指标统计脚本
```

## 2. 领域数据模型

### 2.1 枚举（`core/enums.py`）

所有枚举为 `str, Enum`，序列化即字面值；新增值必须同步 JSON Schema 与迁移说明。

| 枚举 | 值 | 需求出处 |
| --- | --- | --- |
| `BookType` | `native_pdf, scan_pdf, mixed_pdf, unknown_pdf, epub, txt, scan_image_folder` | 5.2 |
| `ContentOrigin` | `native, scan, mixed, unknown` | 5.2 |
| `PageCountKind` | `pdf_physical, image_items, epub_fixed_pages, unknown, not_applicable` | 5.2 |
| `TextLayerStatus` | `native, ocr, mixed, none, unusable, unknown, not_applicable` | 5.2 |
| `TocValidity` | `valid, partial, broken, absent, unknown` | 5.2 |
| `TocKind` | `pdf_outline, epub_ncx, epub_nav, page_links` | 5.2 |
| `CompletenessStatus` | `unknown, suspected_incomplete, confirmed_incomplete, confirmed_complete` | 5.2、6.6 |
| `MatchStatus` | `not_attempted, matched, ambiguous, rejected, not_found, unavailable` | 5.2 |
| `ReviewStatus` | `not_needed, pending, confirmed, rejected` | 5.2 |
| `BookmarkStatus` | `not_attempted, skipped, analyzing, needs_review, ready, writing, completed, partial, failed, interrupted` | 5.4、10.5 |
| `ArtifactAvailability` | `available, missing, changed, unknown` | 5.4 |
| `ObservationStatus` | `observed, unnumbered, unreadable, not_scanned, ambiguous` | 8.1 |
| `MappingMethod` | `direct_ocr, existing_text, existing_page_label, inferred_segment, title_anchor, manual, derived_from_child` | 8.1、7.5 |
| `LabelStyle` | `arabic, roman_lower, roman_upper, chinese_num, prefixed, other, unknown` | 8.1、8.2 |
| `PageRegion` | `full, left, right, custom` | 8.1 |
| `StageState` | `not_started, running, done, skipped, failed, interrupted, budget_stopped` | 10.4、10.5 |
| `Tristate` | `true, false, unknown`（用于 `has_builtin_toc` 等三态字段的内部表达；导出为 `true/false/null`） | G-03 |
| `IdentifierRole` | `current_edition, original_edition, hardcover, paperback, ebook, set, volume, unknown` | 6.4.6 |
| `ProvenanceSource` | `human, page_evidence, authoritative_bib, file_metadata, other_candidate, filename_guess` | 6.5 |

`ProvenanceSource` 的顺序即 6.5 的默认字段优先级，`policy.field_priority` 以其序数比较，禁止在代码中另写一份优先级常量。

### 2.2 核心 dataclass（节选，全部 `frozen=True` 或显式不可变构造）

```python
# core/models/resource.py
@dataclass(frozen=True, slots=True)
class ResourceLocation:
    root_id: str                 # 配置中根目录的稳定 ID
    relative_path: str           # 相对 root 的 POSIX 形式（跨平台可迁移，4.4）
    display_path: str            # 当前平台完整路径
    available: bool
    is_primary: bool
    first_seen_at: datetime
    last_seen_at: datetime
    path_history_ref: str | None  # 指向 path 变更链

@dataclass(frozen=True, slots=True)
class PageManifestItem:
    order: int                   # 1-based
    relative_path: str
    sha256: str | None           # 解码/读取失败为 None（不造假，4.4）
    byte_size: int | None
    width: int | None
    height: int | None
    decode_status: Literal["ok", "corrupt", "unreadable", "unchecked"]

@dataclass(frozen=True, slots=True)
class Resource:
    schema_version: str
    resource_id: str             # "file:sha256:<hex>" | "bundle:sha256:<hex>"
    book_type: BookType
    content_origin: ContentOrigin
    classification_confidence: float | None
    locations: tuple[ResourceLocation, ...]
    file_size: int | None
    page_count_local: int | None
    page_count_kind: PageCountKind
    content_document_count: int | None
    epub_page_label_count: int | None
    page_count_declared: int | None
    text_layer_status: TextLayerStatus
    has_builtin_toc: Tristate
    toc_structure_present: Tristate
    toc_validity: TocValidity
    toc_kind: tuple[TocKind, ...]
    has_page_toc_links: Tristate
    has_visual_toc: Tristate
    page_manifest: tuple[PageManifestItem, ...] | None
    quality_flags: tuple[str, ...]
    completeness_status: CompletenessStatus
    match_status: MatchStatus
    match_confidence: float | None
    review_status: ReviewStatus
    tags_auto: tuple[str, ...]
    tags_user: tuple[str, ...]          # 6.6：自动与用户标签分离
    created_at: datetime
    updated_at: datetime
```

```python
# core/models/metadata.py
@dataclass(frozen=True, slots=True)
class Contributor:
    name: str
    name_raw: str
    role: Literal["author","editor","translator","corporate","illustrator","unknown"]
    order: int

@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal | None       # 定点，禁止 float（5.1）
    currency: str | None         # ISO 4217；未知为 None
    raw: str | None
    scope: Literal["single_volume","set","range","unknown"]

@dataclass(frozen=True, slots=True)
class Identifier:
    kind: Literal["isbn10","isbn13","cip","provider_id","other"]
    raw: str
    normalized: str | None
    valid: Tristate              # 校验位/格式校验结果
    role: IdentifierRole
    adopted: bool
    evidence_refs: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class FieldValueCandidate:
    field: str
    value: Any
    source: ProvenanceSource
    provider: str | None         # google_books / tesseract / vision:<model> / manual
    confidence: float | None
    evidence_refs: tuple[str, ...]
    fetched_at: datetime | None
    rule_id: str | None
    scoring_version: str | None

@dataclass(frozen=True, slots=True)
class FieldProvenance:
    field: str
    adopted: FieldValueCandidate | None
    candidates: tuple[FieldValueCandidate, ...]
    conflict: bool
    locked_by_human: bool
    reason: str                  # 采纳原因（规则 ID + 说明）
```

```python
# core/models/toc.py
@dataclass(frozen=True, slots=True)
class PrintedPage:
    raw: str | None
    style: LabelStyle
    value: int | None
    prefix: str | None
    numbering_domain: str | None
    domain_candidates: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class Target:
    pdf_page: int | None         # 1-based（ARCH-06）
    page_region: PageRegion
    position: Position | None    # 坐标约定见本规格 11.3
    mapping_method: MappingMethod
    segment_id: str | None
    candidate_targets: tuple[int, ...]
    evidence_refs: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class TocEntry:
    entry_id: str                # "toc-%04d"，同一 analysis_version 内稳定唯一
    parent_id: str | None
    level: int                   # 首节点 1
    line_raw: str
    number_raw: str | None
    title_raw: str
    title: str
    printed_page: PrintedPage
    target: Target
    source_page: int             # 条目所在目录页（1-based 物理页）
    source_bbox: BBox | None
    confidence: EntryConfidence
    human_confirmed: bool
    review_status: ReviewStatus
    issues: tuple[str, ...]      # ERR-* / 规则 ID
```

```python
# core/models/paging.py
@dataclass(frozen=True, slots=True)
class PageObservation:
    pdf_page: int                # 1-based，全书每页必须有一条（8.1）
    page_region: PageRegion
    printed_label_raw: str | None
    label_style: LabelStyle
    label_value: int | None
    label_prefix: str | None
    numbering_domain: str | None
    segment_id: str | None
    observation_status: ObservationStatus
    method: MappingMethod
    confidence: float | None
    evidence_refs: tuple[str, ...]
    candidates: tuple[LabelCandidate, ...]

@dataclass(frozen=True, slots=True)
class MappingSegment:
    segment_id: str
    numbering_domain: str
    style: LabelStyle
    printed_range: tuple[int, int]
    physical_range: tuple[int, int]
    offset: int | None           # 仅单页连续段有效（8.3）
    anchors: tuple[int, ...]     # 参与拟合的 pdf_page
    anchor_count: int
    source: Literal["auto","manual","manual_verified"]
    confidence: float | None
    anomalies: tuple[str, ...]
```

### 2.3 兼容展示字段的生成规则（5.1）

`author`、`isbn_cn`、`quality`、`local_path` 为派生只读字段，由规范字段函数式生成，数据库中以视图或生成列表达，禁止独立编辑：

| 展示字段 | 生成规则 |
| --- | --- |
| `author` | `contributors` 中 `role in (author, corporate)` 按 `order` 以 `" / "` 连接；无作者但有 editor 时用 `"<名> 编"`（中文）/`"<name> (ed.)"`（英文），语言取 `languages[0]` |
| `isbn_cn` | `identifiers` 中 `role=current_edition` 且书目语言含 `zh` 的有效 ISBN-13，否则 `null` |
| `quality` | 由 `quality_flags` + 三维质量结论渲染的短语，如 `清晰度良好/完整性未知` |
| `local_path` | `locations` 中 `is_primary and available` 的 `display_path`；无可用副本时取最后已知主路径并置 `location_status=missing` |
| `isbn` | `identifiers` 中 `adopted=true and kind=isbn13` 优先，其次 `isbn10`；歧义未决时为 `null`（6.4.6） |

## 3. 数据库设计（SQLite）

### 3.1 通用规约

- `PRAGMA journal_mode=WAL; synchronous=FULL; foreign_keys=ON; busy_timeout=15000;`（10.1 锁等待）
- 所有时间列为 ISO 8601 带时区字符串；所有金额为 `TEXT`（十进制字符串）+ 单独 `currency`；禁止 `REAL` 存金额（5.1）。
- 三态字段用 `INTEGER NULL`（1/0/NULL），并在应用层映射为 `Tristate`。
- 每张业务表带 `record_version INTEGER NOT NULL DEFAULT 1`，用于乐观并发与修订冲突检测（9.3.4）。
- 迁移只增不删：升级不得删除未知旧字段数据（10.1），废弃列改名为 `deprecated_<name>` 并保留。

### 3.2 DDL（`infra/migrations/0001_init.sql` 摘录，为完整可执行结构）

```sql
CREATE TABLE schema_meta (
  id                INTEGER PRIMARY KEY CHECK (id = 1),
  schema_version    TEXT NOT NULL,
  idspec_version    TEXT NOT NULL,
  scoring_version   TEXT NOT NULL,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE TABLE migrations (
  version     INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  applied_at  TEXT NOT NULL,
  checksum    TEXT NOT NULL,
  backup_path TEXT                     -- 升级前备份（10.1）
);

CREATE TABLE roots (
  root_id      TEXT PRIMARY KEY,       -- 稳定 ID，跨机器重映射用
  label        TEXT,
  current_path TEXT NOT NULL,
  platform     TEXT NOT NULL,          -- windows/linux/darwin（4.4 跨平台）
  available    INTEGER NOT NULL DEFAULT 1,
  last_seen_at TEXT
);

CREATE TABLE resources (
  resource_id                TEXT PRIMARY KEY,          -- G-04：唯一主记录
  schema_version             TEXT NOT NULL,
  idspec_version             TEXT NOT NULL,
  book_type                  TEXT NOT NULL,
  content_origin             TEXT NOT NULL,
  classification_confidence  REAL,
  file_size                  INTEGER,
  page_count_local           INTEGER,
  page_count_kind            TEXT NOT NULL,
  content_document_count     INTEGER,
  epub_page_label_count      INTEGER,
  page_count_declared        INTEGER,
  text_layer_status          TEXT NOT NULL,
  has_builtin_toc            INTEGER,                   -- 1/0/NULL
  toc_structure_present      INTEGER,
  toc_validity               TEXT NOT NULL,
  has_page_toc_links         INTEGER,
  has_visual_toc             INTEGER,
  builtin_toc_raw_json       TEXT,                      -- 原导航完整逻辑树
  completeness_status        TEXT NOT NULL,
  match_status               TEXT NOT NULL,
  match_confidence           REAL,
  review_status              TEXT NOT NULL,
  processing_status          TEXT NOT NULL,
  source_note                TEXT,
  derived_from_resource_id   TEXT REFERENCES resources(resource_id),
  is_derived_artifact        INTEGER NOT NULL DEFAULT 0,
  record_version             INTEGER NOT NULL DEFAULT 1,
  created_at                 TEXT NOT NULL,
  updated_at                 TEXT NOT NULL
);
CREATE INDEX idx_resources_type   ON resources(book_type);
CREATE INDEX idx_resources_review ON resources(review_status);

CREATE TABLE resource_toc_kinds (
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  toc_kind    TEXT NOT NULL,
  PRIMARY KEY (resource_id, toc_kind)
);

CREATE TABLE resource_locations (
  location_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id     TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  root_id         TEXT REFERENCES roots(root_id),
  relative_path   TEXT NOT NULL,
  display_path    TEXT NOT NULL,
  canonical_key   TEXT NOT NULL,     -- 规范化绝对路径（大小写/Unicode 归一）
  is_primary      INTEGER NOT NULL DEFAULT 0,
  available       INTEGER NOT NULL DEFAULT 1,
  status          TEXT NOT NULL,     -- present/missing/changed/unreadable
  fast_size       INTEGER,
  fast_mtime      TEXT,
  fast_file_id    TEXT,              -- inode/FileId，快速检查用（4.4）
  first_seen_at   TEXT NOT NULL,
  last_seen_at    TEXT NOT NULL
);
-- D-04：同一规范化路径在库内只对应一个当前内容版本
CREATE UNIQUE INDEX ux_locations_canonical_current
  ON resource_locations(canonical_key) WHERE status IN ('present','changed');
CREATE UNIQUE INDEX ux_locations_primary
  ON resource_locations(resource_id) WHERE is_primary = 1;

CREATE TABLE path_history (
  history_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id  TEXT NOT NULL REFERENCES resources(resource_id),
  old_key      TEXT NOT NULL,
  new_key      TEXT,
  change_kind  TEXT NOT NULL,        -- renamed/moved/content_changed/removed
  observed_at  TEXT NOT NULL,
  note         TEXT
);

CREATE TABLE page_manifest (
  resource_id    TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  order_no       INTEGER NOT NULL,   -- 1-based
  relative_path  TEXT NOT NULL,
  sha256         TEXT,
  byte_size      INTEGER,
  width          INTEGER,
  height         INTEGER,
  decode_status  TEXT NOT NULL,
  PRIMARY KEY (resource_id, order_no)
);

CREATE TABLE books (                  -- 书目层（与资源 1:1 当前采纳视图）
  resource_id        TEXT PRIMARY KEY REFERENCES resources(resource_id) ON DELETE CASCADE,
  book_name          TEXT, subtitle TEXT, book_name_en TEXT, original_title TEXT,
  publisher          TEXT,
  publish_date       TEXT, publish_date_precision TEXT, publish_date_raw TEXT,
  edition            TEXT, printing TEXT, printing_date TEXT,
  original_language  TEXT,
  cip_number         TEXT, cip_raw TEXT, cip_verified INTEGER,
  isbn_10            TEXT, isbn_13 TEXT,
  public_price_amount TEXT, public_price_currency TEXT, public_price_raw TEXT,
  public_price_scope TEXT,
  original_price_amount TEXT, original_price_currency TEXT, original_price_raw TEXT,
  series             TEXT, volume_title TEXT, volume_number TEXT,
  binding            TEXT, publication_format TEXT,
  record_version     INTEGER NOT NULL DEFAULT 1,
  updated_at         TEXT NOT NULL
);

CREATE TABLE book_languages (
  resource_id TEXT NOT NULL REFERENCES books(resource_id) ON DELETE CASCADE,
  lang        TEXT NOT NULL,          -- BCP 47
  order_no    INTEGER NOT NULL,
  PRIMARY KEY (resource_id, lang)
);

CREATE TABLE contributors (
  resource_id TEXT NOT NULL REFERENCES books(resource_id) ON DELETE CASCADE,
  order_no    INTEGER NOT NULL,
  name        TEXT NOT NULL,
  name_raw    TEXT,
  role        TEXT NOT NULL,
  PRIMARY KEY (resource_id, order_no)
);

CREATE TABLE subject_class (
  resource_id TEXT NOT NULL REFERENCES books(resource_id) ON DELETE CASCADE,
  scheme      TEXT NOT NULL,          -- clc/subject_term/provider_custom
  code        TEXT, label TEXT, source TEXT,
  PRIMARY KEY (resource_id, scheme, code, label)
);

CREATE TABLE identifiers (
  identifier_id INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id   TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  kind          TEXT NOT NULL,
  raw           TEXT NOT NULL,
  normalized    TEXT,
  valid         INTEGER,              -- 1/0/NULL
  role          TEXT NOT NULL,
  adopted       INTEGER NOT NULL DEFAULT 0,
  evidence_refs TEXT,                 -- JSON 数组
  UNIQUE (resource_id, kind, raw)
);
CREATE INDEX idx_identifiers_norm ON identifiers(kind, normalized);

CREATE TABLE metadata_candidates (
  candidate_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id   TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  provider      TEXT NOT NULL,
  provider_record_id TEXT,
  edition_level INTEGER NOT NULL,     -- 1=edition/volume 级，0=work 聚合（6.5 禁止 0 级填版本字段）
  payload_json  TEXT NOT NULL,        -- 规范化后的候选书目
  raw_ref       TEXT,                 -- 原始响应缓存引用
  match_score   REAL,
  score_detail_json TEXT,             -- 分项得分、硬冲突、规则链
  status        TEXT NOT NULL,        -- adopted/review/rejected/unmatched
  fetched_at    TEXT NOT NULL,
  url           TEXT,
  UNIQUE (resource_id, provider, provider_record_id)
);

CREATE TABLE field_provenance (
  resource_id   TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  field         TEXT NOT NULL,
  candidate_no  INTEGER NOT NULL,
  value_json    TEXT,
  source        TEXT NOT NULL,
  provider      TEXT,
  confidence    REAL,
  evidence_refs TEXT,
  rule_id       TEXT,
  scoring_version TEXT,
  adopted       INTEGER NOT NULL DEFAULT 0,
  locked_by_human INTEGER NOT NULL DEFAULT 0,
  conflict      INTEGER NOT NULL DEFAULT 0,
  reason        TEXT,
  updated_at    TEXT NOT NULL,
  PRIMARY KEY (resource_id, field, candidate_no)
);
CREATE INDEX idx_prov_locked ON field_provenance(resource_id) WHERE locked_by_human = 1;

CREATE TABLE tags (
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  code        TEXT NOT NULL,
  origin      TEXT NOT NULL,          -- auto/user（6.6 分离）
  display_zh  TEXT,
  created_at  TEXT NOT NULL,
  PRIMARY KEY (resource_id, code, origin)
);

CREATE TABLE quality_assessments (
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  dimension   TEXT NOT NULL,          -- clarity/completeness/page_order
  verdict     TEXT NOT NULL,          -- ok/risk/suspected/confirmed_bad/unknown
  score       REAL,
  signals_json TEXT NOT NULL,
  evidence_refs TEXT,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (resource_id, dimension)
);

CREATE TABLE jobs (
  run_id        TEXT PRIMARY KEY,
  tool          TEXT NOT NULL,        -- metadata/bookmarks
  command       TEXT NOT NULL,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  status        TEXT NOT NULL,
  config_hash   TEXT NOT NULL,
  config_snapshot_json TEXT NOT NULL, -- 已脱敏（不含密钥，11.1）
  tool_version  TEXT NOT NULL,
  deps_version_json TEXT NOT NULL,
  exit_code     INTEGER,
  summary_json  TEXT
);

CREATE TABLE job_steps (
  step_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id        TEXT NOT NULL REFERENCES jobs(run_id) ON DELETE CASCADE,
  resource_id   TEXT,
  stage         TEXT NOT NULL,
  state         TEXT NOT NULL,
  source_hash   TEXT,                 -- 阶段完成时绑定的内容 hash（10.4）
  config_digest TEXT,                 -- 该阶段相关配置摘要
  attempt       INTEGER NOT NULL DEFAULT 1,
  error_code    TEXT,
  error_message TEXT,
  recoverable   INTEGER,
  duration_ms   INTEGER,
  checkpoint_json TEXT,
  updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_step_idem ON job_steps(run_id, resource_id, stage, attempt);
CREATE INDEX idx_step_resume ON job_steps(resource_id, stage, state);

CREATE TABLE stage_results (          -- 跨 run 复用的阶段结果索引（10.4）
  resource_id   TEXT NOT NULL,
  stage         TEXT NOT NULL,
  source_hash   TEXT NOT NULL,
  config_digest TEXT NOT NULL,
  state         TEXT NOT NULL,
  result_ref    TEXT,                 -- 缓存/表引用
  completed_at  TEXT NOT NULL,
  PRIMARY KEY (resource_id, stage, source_hash, config_digest)
);

CREATE TABLE toc_analyses (
  analysis_id      TEXT PRIMARY KEY,
  resource_id      TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  analysis_version INTEGER NOT NULL,
  source_hash      TEXT NOT NULL,
  config_hash      TEXT NOT NULL,
  toc_pages_json   TEXT NOT NULL,     -- 选定目录物理页
  toc_candidates_json TEXT,           -- 简目/详目等候选集合（7.3）
  status           TEXT NOT NULL,     -- ready/needs_review/toc_not_found/search_incomplete
  coverage_selected REAL,             -- 相对选定范围
  coverage_all      REAL,             -- 相对全部识别目录（11.2）
  created_at       TEXT NOT NULL,
  UNIQUE (resource_id, analysis_version)
);

CREATE TABLE toc_entries (
  analysis_id   TEXT NOT NULL REFERENCES toc_analyses(analysis_id) ON DELETE CASCADE,
  entry_id      TEXT NOT NULL,
  parent_id     TEXT,
  order_no      INTEGER NOT NULL,
  level         INTEGER NOT NULL,
  line_raw      TEXT,
  number_raw    TEXT,
  title_raw     TEXT NOT NULL,
  title         TEXT NOT NULL,
  printed_raw   TEXT,
  printed_style TEXT,
  printed_value INTEGER,
  printed_prefix TEXT,
  printed_range_end INTEGER,
  numbering_domain TEXT,
  target_pdf_page  INTEGER,           -- 1-based
  target_region    TEXT NOT NULL DEFAULT 'full',
  target_position_json TEXT,
  mapping_method   TEXT,
  segment_id       TEXT,
  candidate_targets_json TEXT,
  source_page      INTEGER,
  source_bbox_json TEXT,
  conf_title       REAL, conf_level REAL, conf_mapping REAL, conf_combined REAL,
  human_confirmed  INTEGER NOT NULL DEFAULT 0,
  review_status    TEXT NOT NULL,
  issues_json      TEXT,
  evidence_refs    TEXT,
  record_version   INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (analysis_id, entry_id),
  FOREIGN KEY (analysis_id, parent_id) REFERENCES toc_entries(analysis_id, entry_id)
);
CREATE INDEX idx_entries_order ON toc_entries(analysis_id, order_no);

CREATE TABLE numbering_domains (
  analysis_id TEXT NOT NULL REFERENCES toc_analyses(analysis_id) ON DELETE CASCADE,
  domain_id   TEXT NOT NULL,
  label       TEXT,
  style       TEXT,
  physical_hint_start INTEGER,
  physical_hint_end   INTEGER,
  source      TEXT NOT NULL,          -- auto/manual
  PRIMARY KEY (analysis_id, domain_id)
);

CREATE TABLE mapping_segments (
  analysis_id     TEXT NOT NULL REFERENCES toc_analyses(analysis_id) ON DELETE CASCADE,
  segment_id      TEXT NOT NULL,
  domain_id       TEXT NOT NULL,
  style           TEXT NOT NULL,
  printed_start   INTEGER, printed_end INTEGER,
  physical_start  INTEGER, physical_end INTEGER,
  offset_value    INTEGER,
  anchor_count    INTEGER NOT NULL,
  anchors_json    TEXT NOT NULL,
  source          TEXT NOT NULL,      -- auto/manual/manual_verified
  confidence      REAL,
  anomalies_json  TEXT,
  PRIMARY KEY (analysis_id, segment_id)
);

CREATE TABLE page_observations (
  analysis_id   TEXT NOT NULL REFERENCES toc_analyses(analysis_id) ON DELETE CASCADE,
  pdf_page      INTEGER NOT NULL,     -- 1-based，全书覆盖
  page_region   TEXT NOT NULL DEFAULT 'full',
  printed_label_raw TEXT,
  label_style   TEXT,
  label_value   INTEGER,
  label_prefix  TEXT,
  domain_id     TEXT,
  segment_id    TEXT,
  observation_status TEXT NOT NULL,
  method        TEXT NOT NULL,
  confidence    REAL,
  candidates_json TEXT,
  evidence_refs TEXT,
  human_confirmed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (analysis_id, pdf_page, page_region)
);
CREATE INDEX idx_obs_reverse ON page_observations(analysis_id, domain_id, label_style, label_value);

CREATE TABLE artifacts (
  artifact_id    TEXT PRIMARY KEY,
  resource_id    TEXT NOT NULL REFERENCES resources(resource_id),
  analysis_id    TEXT REFERENCES toc_analyses(analysis_id),
  artifact_type  TEXT NOT NULL,       -- bookmarked_pdf/partial_pdf/merged_pdf/toc_json/page_map_json/review/evidence
  output_path    TEXT NOT NULL,
  output_sha256  TEXT,
  output_resource_id TEXT,
  source_hash    TEXT NOT NULL,
  config_hash    TEXT NOT NULL,
  mode           TEXT NOT NULL,       -- complete/partial
  bookmark_count INTEGER,
  coverage_selected REAL, coverage_all REAL,
  verification_json TEXT,             -- ALG-16 全部检查项结果
  verified       INTEGER NOT NULL DEFAULT 0,
  availability   TEXT NOT NULL DEFAULT 'unknown',
  created_at     TEXT NOT NULL,
  UNIQUE (output_path)
);
CREATE INDEX idx_artifacts_res ON artifacts(resource_id, artifact_type);

CREATE TABLE bookmark_states (
  resource_id     TEXT PRIMARY KEY REFERENCES resources(resource_id) ON DELETE CASCADE,
  status          TEXT NOT NULL,
  analysis_id     TEXT REFERENCES toc_analyses(analysis_id),
  artifact_id     TEXT REFERENCES artifacts(artifact_id),
  ai_generated_toc INTEGER NOT NULL DEFAULT 0,
  last_error_code TEXT,
  toc_json_path   TEXT, page_map_json_path TEXT, review_report_path TEXT,
  updated_at      TEXT NOT NULL
);

CREATE TABLE review_events (
  event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id       TEXT,
  resource_id  TEXT NOT NULL,
  scope        TEXT NOT NULL,         -- field/entry/mapping/resource/segment
  target_key   TEXT NOT NULL,         -- field 名 / entry_id / pdf_page 等
  action       TEXT NOT NULL,         -- set/clear/confirm/reject/exclude/undo/restore
  before_json  TEXT, after_json TEXT,
  source_hash  TEXT,
  record_version_before INTEGER,
  operator     TEXT, note TEXT,
  created_at   TEXT NOT NULL,
  undone_by    INTEGER REFERENCES review_events(event_id)
);
CREATE INDEX idx_review_res ON review_events(resource_id, created_at);

CREATE TABLE network_cache (
  cache_key   TEXT PRIMARY KEY,       -- provider+query 规范化摘要
  provider    TEXT NOT NULL,
  request_json TEXT NOT NULL,
  response_ref TEXT NOT NULL,         -- blob 缓存引用
  http_status INTEGER,
  fetched_at  TEXT NOT NULL,
  expires_at  TEXT,
  outcome     TEXT NOT NULL           -- ok/not_found/rate_limited/auth_failed/timeout/schema_changed
);

CREATE TABLE recognition_cache (
  cache_key    TEXT PRIMARY KEY,      -- ALG-18 缓存键
  resource_id  TEXT NOT NULL,
  pdf_page     INTEGER,
  region       TEXT,
  engine       TEXT NOT NULL,
  engine_version TEXT,
  model        TEXT, prompt_version TEXT, schema_version TEXT,
  render_params_json TEXT NOT NULL,
  result_ref   TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  bytes        INTEGER
);
CREATE INDEX idx_reccache_res ON recognition_cache(resource_id, pdf_page);

CREATE TABLE budget_usage (
  run_id     TEXT NOT NULL REFERENCES jobs(run_id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,           -- bib_request/vision_call/ocr_page/render_page/token
  provider   TEXT,
  resource_id TEXT,
  used       INTEGER NOT NULL DEFAULT 0,
  limit_value INTEGER,
  PRIMARY KEY (run_id, kind, provider, resource_id)
);

CREATE TABLE skipped_objects (        -- D-06 跳过对象与原因
  run_id   TEXT NOT NULL REFERENCES jobs(run_id) ON DELETE CASCADE,
  path     TEXT NOT NULL,
  kind     TEXT NOT NULL,
  reason   TEXT NOT NULL,
  detail_json TEXT,
  PRIMARY KEY (run_id, path, reason)
);

CREATE TABLE txt_probes (            -- 5.2/6.2：TXT 的编码与字符统计必须可持久化与可导出
  resource_id     TEXT PRIMARY KEY REFERENCES resources(resource_id) ON DELETE CASCADE,
  encoding        TEXT,             -- 采纳编码；未确定为 NULL（不写 "unknown"）
  encoding_source TEXT NOT NULL,    -- bom/declared/detected/manual
  encoding_confidence REAL,         -- 检测置信度；手动指定为 100
  byte_count      INTEGER,
  char_count      INTEGER,
  decode_error_count INTEGER,
  decode_status   TEXT NOT NULL,    -- ok/partial/failed/unchecked
  candidates_json TEXT,             -- 候选编码及各自错误数
  head_sample     TEXT,             -- 开头文本样本（截断，供复核）
  updated_at      TEXT NOT NULL
);

CREATE TABLE path_errors (            -- 4.4 无法读取内容时的路径级错误（不造假 ID）
  error_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id    TEXT, canonical_key TEXT NOT NULL,
  error_code TEXT NOT NULL, message TEXT,
  observed_at TEXT NOT NULL
);
```

### 3.3 唯一性与约束到需求的映射

| 需求 | 数据库保障 |
| --- | --- |
| G-04 一资源一主记录 | `resources.resource_id` 主键；`metadata_candidates`、`identifiers`、`artifacts` 均以 `resource_id` 外键关联；无“按路径建记录”的写入路径 |
| D-04 同一规范化路径唯一当前版本 | `ux_locations_canonical_current` 部分唯一索引 |
| 4.4 多副本 | `resource_locations` 一对多 + `ux_locations_primary` |
| 10.1 不留半条主记录 | 单事务内写 `resources + locations + books + provenance`；`UnitOfWork` 强制（4.2） |
| 10.1 输出路径互斥 | `artifacts.output_path` 唯一 + 文件系统锁（12.2） |
| 9.3 冲突检测 | `record_version` + `review_events.record_version_before` |
| 10.3.9 对账恢复 | `artifacts.verification_json + output_sha256`，配合 `bookmark_states.ai_generated_toc` 仅在事务提交后置 1 |

## 4. 端口与适配器规格

所有端口以 `typing.Protocol` 定义，参数与返回值只使用领域类型与标准库类型。适配器必须实现 `capabilities()` 与 `selfcheck()`，供 `doctor` 命令与降级决策使用（需求 12.1 依赖自检）。

### 4.1 内容读取端口

```python
# ports/pdf.py
class PdfReader(Protocol):
    def open(self, path: Path, password: str | None = None) -> "PdfHandle": ...

class PdfHandle(Protocol):
    page_count: int                      # 物理页数
    is_encrypted: bool
    needs_password: bool
    permissions: frozenset[str]
    has_signature: bool                  # 7.1 数字签名默认跳过
    def info_dict(self) -> dict[str, str | None]: ...
    def xmp(self) -> str | None: ...
    def page_geometry(self, page: int) -> PageGeometry:  # 1-based
        """返回 MediaBox/CropBox(pt)、rotate(0/90/180/270)、显示宽高。"""
    def page_labels(self) -> list[PageLabelRange] | None: ...       # 8.2.5 仅作候选
    def outline(self) -> OutlineNode | None:
        """完整逻辑树：title, level, 子节点, 原始目标(raw_dest), 目标类型, 解析后 1-based 页, 有效性, 可得样式。"""
    def page_link_annots(self, page: int) -> list[LinkAnnot]: ...   # 页面内目录链接，独立于 outline
    def extract_text(self, page: int, mode: Literal["plain","blocks","words"]) -> TextExtract: ...
    def page_image_stats(self, page: int) -> PageImageStats:
        """整页图像覆盖比、图像数量、图像像素尺寸、是否单幅整页图。"""
    def embedded_image_digests(self, page: int) -> list[ImageRef]:
        """xref、stream sha256、filter 链、宽高、bpc；用于内容保持验证（ALG-16）。"""
    def render(self, page: int, dpi: int, clip: Rect | None, *, gray: bool = False) -> RenderedPage:
        """只产生内存/临时图像，禁止写入源目录（ARCH-01）。"""
    def close(self) -> None: ...
```

```python
# ports/pdf.py（写入端口）
class PdfWriter(Protocol):
    name: str                                   # "pymupdf" | "pikepdf"
    def capabilities(self) -> WriterCaps:
        """keep_encryption / keep_annots / keep_attachments / keep_xmp / no_recompress"""
    def write_outline(
        self, src: Path, dst_tmp: Path, outline: list[OutlineWriteItem],
        *, password: str | None, preserve: PreservePolicy
    ) -> WriteReport:
        """dst_tmp 必须与最终输出同文件系统；实现不得触碰 src（只读打开）。
        无法满足 preserve 中任一必需项时抛 PreserveUnsupported，不得静默降级（需求 10.3.2/10.3.4）。"""
```

```python
# ports/epub.py
class EpubReader(Protocol):
    def read(self, path: Path, limits: ArchiveLimits) -> EpubDoc:
        """limits：最大解压总字节、最大条目数、单条目最大字节、禁止绝对/穿越路径、
        禁用外部实体与 DTD（需求 13.3）。"""

class EpubDoc(Protocol):
    opf_metadata: dict[str, list[MetaValue]]     # dc:* + meta refines，保留原始属性
    identifiers: list[Identifier]                # 含 scheme/type（isbn/uuid/doi/other）
    spine: list[str]
    content_document_count: int
    nav_ncx: OutlineNode | None                  # EPUB 2 NCX
    nav_doc: OutlineNode | None                  # EPUB 3 nav[epub:type=toc]（R1）
    page_list: list[PageLabelItem] | None        # nav[epub:type=page-list]（R1 §7.4）
    rendition_layout: Literal["reflowable","pre-paginated","unknown"]
    def validate_nav_targets(self, node: OutlineNode) -> NavValidation:
        """校验文件存在与片段 ID 存在，返回 valid/partial/broken 与逐项结果。"""
```

```python
# ports/txt.py
class TxtReader(Protocol):
    def probe(self, path: Path) -> TxtProbe:
        """BOM → 声明编码 → 候选检测(utf-8, utf-16le/be, gb18030, big5, latin-1)；
        返回 encoding、confidence、char_count、byte_count、decode_error_count、
        head_text(前 8 KiB)、tail_text(后 4 KiB)。不静默替换坏字节（需求 6.2）。"""

# ports/image.py
class ImageReader(Protocol):
    def probe(self, path: Path, limits: ImageLimits) -> ImageProbe:
        """尺寸、模式、EXIF 方向、DPI(若可信)、解码状态；受最大像素与内存限制保护。"""
    def preprocess(self, src: ImageSource, ops: PreprocessOps) -> RenderedPage:
        """旋转/去斜/裁剪/对比度增强，仅用于识别（需求 M-03），只写临时文件。"""
```

### 4.2 存储端口

```python
# ports/repo.py
class UnitOfWork(Protocol):
    def __enter__(self) -> "Repositories": ...
    def __exit__(self, *exc) -> bool:
        """异常时整体回滚，禁止留下半条主记录（需求 10.1）。"""

class ResourceRepo(Protocol):
    def upsert_resource(self, res: Resource, *, expected_version: int | None) -> int:
        """按 resource_id upsert；expected_version 不匹配时抛 ConcurrentModification。"""
    def find_by_content_id(self, resource_id: str) -> Resource | None: ...
    def find_by_canonical_path(self, key: str) -> Resource | None: ...
    def upsert_location(self, resource_id: str, loc: ResourceLocation) -> None: ...
    def mark_missing(self, location_id: int) -> None: ...          # 10.4 不删除记录

class ProvenanceRepo(Protocol):
    def write_field(self, resource_id: str, prov: FieldProvenance) -> None:
        """locked_by_human=1 的字段：仅写入 candidates 与 conflict，不改 adopted（ARCH-05）。"""

class StageRepo(Protocol):
    def get_reusable(self, resource_id: str, stage: str, source_hash: str,
                     config_digest: str) -> StageResult | None: ...
    def record(self, run_id: str, step: StepRecord) -> None: ...
```

写者模型：所有 `UnitOfWork` 只在单写者线程（`infra/sqlite_repo/writer.py` 的 `DbWriter`）中执行，工作进程通过队列提交“写命令对象”（可序列化 dataclass），保证 ARCH-D3。

### 4.3 识别端口

```python
# ports/ocr.py
class OcrEngine(Protocol):
    name: str
    def selfcheck(self) -> SelfCheck:
        """分别检查 Python 包、外部引擎可执行文件、语言包（需求 13.1）；
        缺任一项返回 ERR_OCR_UNAVAILABLE / ERR_LANGUAGE_DATA_MISSING。"""
    def recognize(self, image: RenderedPage, langs: Sequence[str],
                  hints: OcrHints) -> OcrResult:
        """OcrResult：words[(text, bbox, conf|None)]、lines、blocks、
        engine_version、raw_conf_scale、orientation。引擎不提供的项必须为 None（M-04）。"""
```

```python
# ports/vision.py
class VisionModel(Protocol):
    name: str
    def capabilities(self) -> VisionCaps: ...
    def infer(self, task: VisionTask, images: Sequence[ImagePayload],
              *, schema: JsonSchema, budget: CallBudget) -> VisionResult:
        """约束：
        1) 必须以结构化输出（JSON Schema 校验）返回，校验失败按 max_retries 重试后失败（M-05）；
        2) 结果中关键字段必须带 evidence（页、bbox 或引用文本），缺失即判为不可采纳；
        3) 允许返回多候选，禁止强制二选一（M-06）；
        4) 自报分数写入 model_self_score，不参与与 OCR 分数的直接比较（9.1）；
        5) allow_remote_images=false 时远程适配器必须拒绝调用（13.3）。"""
```

`VisionTask` 枚举：`page_classify`（封面/版权页/CIP/目录/正文）、`copyright_fields`（书目字段结构化）、`toc_extract`（目录条目与层级）、`page_number_read`（页码区域）。每个任务对应 `schemas/vision_output.schema.json` 中的一个 `$defs`，提示词以模板文件存放于 `adapters/vision_*/prompts/<task>.<prompt_version>.txt`，`prompt_version` 进入缓存键。

### 4.4 书目源端口

```python
# ports/bib.py
class BibProvider(Protocol):
    name: str
    requires_credentials: bool
    def selfcheck(self) -> SelfCheck: ...          # 区分未配置凭据/鉴权失败
    def query_by_isbn(self, isbn13: str) -> ProviderResponse: ...
    def query_by_fields(self, q: BibQuery) -> ProviderResponse: ...
    def query_by_cip(self, cip: str) -> ProviderResponse:
        """无此能力的适配器返回 Unsupported，不得伪造结果。"""
```

`ProviderResponse` 必须携带 `outcome ∈ {ok, not_found, rate_limited, auth_failed, unconfigured, timeout, schema_changed}`，以及 `records: list[ProviderRecord]`，每条记录含 `edition_level`（1=edition/volume，0=work 聚合）。`edition_level=0` 的记录禁止用于填充 `isbn/publish_date/edition/price`（需求 6.5）。

首版适配器：

| 适配器 | 说明 | 需求 |
| --- | --- | --- |
| `bib_google_books` | `volumes?q=isbn:<isbn13>`，`key` 从 `api_key_env` 读；默认 `enabled: false`（无凭据不报错，仅 `unconfigured`） | R3、6.5 |
| `bib_open_library` | 默认启用但 `lookup_mode: low_volume_cached`，硬编码 `max_requests_per_second<=1`、必带 `User-Agent`（含项目名与联系方式配置项）、强制读缓存 | R4 |
| `bib_local_table` | 读用户 JSON 书目表（`schemas/catalog.schema.json` 子集），离线可用，`edition_level` 由文件声明 | 6.5 |
| `bib_duxiu`（占位） | 只提供 `selfcheck() -> unconfirmed_provider`，默认不可启用；接入前需补充访问条件 ADR | 6.5、17 |

### 4.5 基础设施端口

| 端口 | 职责 | 关键约束 |
| --- | --- | --- |
| `HttpClient` | 连接复用、超时、重试、退避、`Retry-After`、代理、缓存协商 | 不得通过换 IP/并发绕过限流（6.5）；每次调用计入 `budget_usage` |
| `BlobCache` | 渲染页图、OCR 结果、模型响应、网络原始响应 | 键为内容寻址；`kind ∈ {render, ocr, vision, http, evidence}`；`evidence` 与人工数据不参与容量清理（10.4） |
| `EventSink` | `events.jsonl` 结构化事件 | 单行 JSON，含 `run_id/stage/resource_id/severity/code`；密钥过滤器强制 |
| `ProgressSink` | 终端进度 | 不显示虚假 ETA（13.2）；显示已发现/当前阶段/已处理页/OCR 与模型用量/待复核/错误 |
| `Clock` | 时间注入 | 测试可冻结，保证输出可比对（ARCH-10） |
| `LockManager` | 资源锁与输出锁 | 见 12.2 |

## 5. 配置系统规格

### 5.1 加载与合并

```
default.yaml（随包）→ 用户配置(--config) → 单书配置(<book>.ebook.yaml 或 --book-config)
→ 命令行覆盖(--set key=value / 专用参数)
```

实现步骤（`infra/config/loader.py`）：

1. `yaml.safe_load`（禁止 `Loader`/自定义标签，需求 11.1）；自定义 `SafeLineLoader` 记录每个键的文件与行号，用于报错定位。
2. 重复键检测：`safe_load` 默认后键覆盖前键，必须改写 `construct_mapping` 在重复键时抛 `ERR_CONFIG_DUPLICATE_KEY`。
3. 合并：映射按键深度合并；序列整体替换（11.1）。合并结果记录每个叶子的来源层级，`config show-effective` 输出 `value + origin`。
4. 校验：JSON Schema（`schemas/config.schema.json`，`additionalProperties: false` 全层生效）+ 语义校验器（5.3 表）。
5. 密钥解析：仅接受 `*_env` 形式的环境变量名；若配置中出现疑似密钥字面值（长度≥20 的高熵字符串出现在 `*_key`/`token` 键）直接报错。快照与日志写入前经 `redact()`。
6. 路径解析：配置文件内相对路径以配置文件所在目录为基准；命令行路径以 CWD 为基准（11.1）。解析后统一为绝对路径并记录两者。
7. 冻结：产出 `EffectiveConfig`（不可变），计算 `config_hash = sha256(canonical_json(config_without_secrets))`，以及各阶段 `config_digest`（5.4）。

### 5.2 配置契约

采用需求 11.2 的 YAML 作为默认值基线，逐键补齐类型、范围与语义（`schemas/config.schema.json` 为权威）。新增/明确的键：

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `schema_version` | string | `"1.0"` | 必填，与 `SCHEMA_VERSION` 主版本一致，否则 `ERR_CONFIG_SCHEMA_VERSION` |
| `input.roots[]` | array<path> | `["./books"]` | 每项可写 `{path, root_id, label}`；纯字符串时 `root_id = sha256(canonical_path)[:16]` |
| `input.max_depth` | int/null | `null` | D-02 |
| `input.include_globs[]` | array | `[]` | 空表示不限制 |
| `input.min_file_bytes` | int | `1024` | D-02 大小门槛；显式指定文件不受限（D-06） |
| `input.type_overrides[]` | array | `[]` | `{path_glob, book_type}`，手动类型覆盖（D-02） |
| `input.scan_folder.force_accept[]` / `force_exclude[]` | array<glob> | `[]` | 4.2 强制接受/排除 |
| `input.scan_folder.member_manifest` | path/null | `null` | 书册清单（4.2） |
| `metadata.copyright_page_search.max_extra_pages` | int | `20` | M-01 预算扩展上限 |
| `metadata.barcode_enabled` | bool | `false` | M-07 可选条码 |
| `network.providers[].max_requests_per_run` | int/null | 继承全局 | 每源限额 |
| `network.user_agent_contact` | string/null | `null` | Open Library 等要求可联系标识；为空时该源降级为禁用并给出原因（R4） |
| `ocr.psm_profiles` | object | 见默认 | 不同任务（版权页/目录/页码）的引擎参数集 |
| `ocr.page_timeout_seconds` | int | `60` | 13.2 |
| `vision.max_retries` | int | `2` | 结构化输出校验失败重试 |
| `vision.prompt_version` | string | `"1"` | 进入缓存键 |
| `bookmarks.writer_backend` | enum | `pymupdf` | `pymupdf`/`pikepdf`（ARCH-D4） |
| `bookmarks.signature_policy` | enum | `skip` | `skip` 唯一允许值（7.1），`process` 需显式 ADR |
| `bookmarks.page_mapping.pages_scan_batch` | int | `16` | 分批渲染批大小 |
| `bookmarks.page_mapping.sample_mode` | enum | `full` | `full`/`sampled`；`sampled` 必须记录未扫描区间（8.2.6） |
| `bookmarks.verification.render_dpi` | int | `100` | 内容保持比对 DPI（ALG-16） |
| `bookmarks.verification.sample_pages` | int | `12` | 分布式抽样页数；验收模式为 `all` |
| `bookmarks.verification.mode` | enum | `sampled` | `sampled`/`all`（验收集用 `all`，15.3） |
| `output.evidence_enabled` | bool | `true` | 10.2 `evidence/` |
| `output.per_book_subdir` | bool | `true` | 10.2 |
| `runtime.stage_force[]` | array<stage> | `[]` | 强制重跑指定阶段（10.4） |
| `runtime.io_workers` | int | `4` | hash/IO 线程；与 `workers`（解析进程）分离 |
| `policy.scoring_version` | string | 由代码提供，只读 | 出现在配置中即报错，避免人为改分 |

### 5.3 语义校验规则（处理前必须全部通过）

| 编号 | 规则 | 失败码 |
| --- | --- | --- |
| CFG-01 | `output.overwrite_source` 必须为 `false`，出现 `true` 立即报错 | `ERR_CONFIG_FORBIDDEN_VALUE` |
| CFG-02 | `output.directory`、`output.database` 不得位于任一 `input.roots` 之内，除非同时被 `exclude_globs` 覆盖；比较需解析符号链接与硬链接别名（7.1） | `ERR_CONFIG_OUTPUT_INSIDE_INPUT` |
| CFG-03 | `bookmarks.partial_output=false` 时 `unmapped_policy` 不得为 `write_anyway`（该值不存在，仅允许 `review`/`omit_and_report`） | `ERR_CONFIG_CONTRADICTION` |
| CFG-04 | `page_mapping.offset_mode` 为整数或 `single_offset` 时，必须同时提供唯一 `numbering_domain` 与 `physical_range`，否则拒绝全书套用（11.1） | `ERR_CONFIG_OFFSET_SCOPE` |
| CFG-05 | 所有 `regex` 必须可编译，且不得含灾难性回溯模式（嵌套量词检测 + 编译期 100 ms 试跑超时） | `ERR_CONFIG_BAD_REGEX` |
| CFG-06 | `toc_pattern.rules[].priority` 必须唯一；`level` ∈ [1, 6] | `ERR_CONFIG_RULE_PRIORITY` |
| CFG-07 | 阈值范围：`confidence.*` ∈ [0,100]；`metadata_auto_accept >= metadata_review_min`；`mapping_accept >= entry_accept` 不强制但需警告 | `ERR_CONFIG_THRESHOLD_RANGE` |
| CFG-08 | `vision.enabled=true` 且 `provider` 为远程时，`allow_remote_images` 必须显式设置；`api_key_env` 指向的环境变量必须存在 | `ERR_CONFIG_VISION_INCOMPLETE` |
| CFG-09 | `--offline` 与 `network.enabled=true` 并存时，以 `--offline` 生效并记录 `overridden_by_cli` 事件；`--offline` 与远程 `vision.provider` 并存时禁用该 provider | 警告事件 |
| CFG-10 | `min_segment_anchors` 默认与下限均为 `3`（需求 8.3 建议值）。允许配置为 `2` 仅当同时显式设置 `page_mapping.allow_two_anchor_segments: true`；此时该段强制打 `low_anchor_count`、置信度上限 70，且永不进入自动写入（只能人工确认），见 ALG-13/ALG-14。配置 `<2` 直接报错 | `ERR_CONFIG_THRESHOLD_RANGE` |
| CFG-11 | `manual_segments` 内 `printed_range`/`physical_range` 长度一致、单调、不重叠；`offset` 与两范围自洽 | `ERR_MANUAL_SEGMENT_INVALID` |
| CFG-12 | `image_extensions` 与 `supported_files` 不得交叉 | `ERR_CONFIG_CONTRADICTION` |
| CFG-13 | 未知键、类型不符一律报错（`additionalProperties:false`），错误信息含文件名与行号 | `ERR_CONFIG_UNKNOWN_KEY` |

### 5.4 阶段配置摘要（`config_digest`）

每个阶段只依赖配置的一个子集；`config_digest[stage] = sha256(canonical_json(subset))`。子集定义写在 `core/policy/config_scope.py`，为增量复用的正确性来源（10.4：仅样式变化只重写书签、仅引擎变化只失效识别缓存）。

| 阶段 | 依赖子集 |
| --- | --- |
| `discover` | `input.*`（不含 `txt.encoding`） |
| `identify` | `runtime.hash_check_mode`、`IDSPEC_VERSION` |
| `probe/classify` | `classify.*`（抽样参数）、适配器版本 |
| `local_extract` | `metadata.local_first`、`input.txt.*`、适配器版本 |
| `ocr_meta` | `ocr.*`、`metadata.front_pages/back_pages/expand_search`、`vision.*`（若启用）、prompt 版本 |
| `normalize` | `metadata.*`、`policy.scoring_version` |
| `bib_enrich` | `network.*`、provider 列表与限额、`cache_ttl_days` |
| `version_match` | `confidence.metadata_*`、`candidate_gap_min`、`scoring_version` |
| `toc_locate` | `bookmarks.toc_search.*`、`ocr.*`、`vision.*` |
| `toc_parse` | `bookmarks.toc_pattern.*`、`include_toc_backmatter_entries` |
| `page_scan` | `bookmarks.page_mapping.styles/scan_mode/margin_*/render dpi` |
| `mapping` | `page_mapping.offset_mode/min_segment_anchors/manual_*`、`confidence.mapping_accept` |
| `plan/apply` | `bookmarks.output_style.*`、`partial_output`、`unmapped_policy`、`writer_backend`、`entry_accept` |
| `verify` | `bookmarks.verification.*` |

`output_style` 只影响 `plan/apply`，因此改标题模板不会使 `page_scan`/`mapping` 失效（满足“仅样式变化时重写书签”）。

## 6. 交换文件与 JSON Schema

### 6.1 文件清单与必需性

| 文件 | 生成者 | 必需性 | Schema |
| --- | --- | --- | --- |
| `catalog.sqlite` | 脚本一 | 必需 | 第 3 章 DDL |
| `catalog.json` | 脚本一 | 必需 | `catalog.schema.json` |
| `run.log` | 两者 | 必需 | 文本，见 10.4 |
| `events.jsonl` | 两者 | 必需 | `events.schema.json` |
| `summary.json` | 两者 | 必需 | `summary.schema.json` |
| `review.json` + `review.md`(或 `.html`) | 有复核问题时 | 必需 | `review.schema.json` |
| `toc.json` | 书签分析 | 必需 | `toc.schema.json` |
| `page_map.json` | 书签分析 | 必需 | `page_map.schema.json` |
| `manifest.json` | 书签分析 | 必需 | `manifest.schema.json` |
| `evidence/` | 有复核证据时 | 必需 | 6.6 |
| `<stem>.<id_short>.bookmarked.pdf` | 写入成功 | 条件 | — |
| `<stem>.<id_short>.partial.bookmarked.pdf` | 部分模式 | 条件 | — |

`id_short = resource_id` 摘要前 12 位十六进制。输出目录布局（`per_book_subdir: true`）：

```
ebook-output/
├── catalog.sqlite  catalog.json  run.log  events.jsonl  summary.json
├── review/review.json  review/review.md
└── books/<id_short>-<safe_stem>/
    ├── toc.json  page_map.json  manifest.json  review.json  review.md
    ├── evidence/page-0007.png  evidence/entry-toc-0001.png  evidence/anchor-81.png
    └── <safe_stem>.<id_short>.bookmarked.pdf
```

### 6.2 文件名安全化（10.2）

`safe_stem = sanitize(stem)`：

1. Unicode NFC 规范化；保留中日韩字符。
2. 替换 `<>:"/\|?*`、控制字符（0x00–0x1F）、行尾空白与点为 `_`。
3. Windows 保留名（`CON, PRN, AUX, NUL, COM1-9, LPT1-9`，含带扩展名形式）前加 `_`。
4. 截断到 `min(80, 可用字节)`（按 UTF-8 字节计，不截断到半个码位），截断后附 `~<sha1[:6]>`。
5. 长路径：Windows 上若最终绝对路径 > 240 字符，改用 `<id_short>` 作为目录名并在 `manifest.json` 记录 `display_name`；不使用 `\\?\` 前缀以外的技巧，必要时以 `\\?\` 打开。
6. 目标已存在：按 `existing_output_policy` 处理（8.14），永不覆盖。

### 6.3 `catalog.json`（快照，非展示摘要）

```json
{
  "schema_version": "1.0",
  "idspec_version": "1",
  "scoring_version": "1",
  "snapshot_id": "snap-2026-09-09T00-02-25Z-3f9c1a",
  "exported_at": "2026-09-09T00:02:25+08:00",
  "tool": {"name": "ebkit", "version": "1.0.0", "deps": {"pymupdf": "1.24.x", "tesseract": "5.3.4"}},
  "roots": [{"root_id": "r-9f1c", "current_path": "/data/books", "platform": "linux", "available": true}],
  "resources": [
    {
      "resource_id": "file:sha256:<digest>",
      "book_type": "scan_pdf",
      "content_origin": "scan",
      "classification_confidence": 93.5,
      "local_path": "/data/books/zh/example.pdf",
      "local_paths": [
        {"root_id": "r-9f1c", "relative_path": "zh/example.pdf",
         "available": true, "is_primary": true,
         "first_seen_at": "2026-09-01T10:00:00+08:00",
         "last_seen_at": "2026-09-09T00:00:10+08:00"}
      ],
      "file_size": 128375291,
      "page_count_local": 412, "page_count_kind": "pdf_physical",
      "page_count_declared": 408,
      "content_document_count": null, "epub_page_label_count": null,
      "text_layer_status": "ocr",
      "has_builtin_toc": false, "toc_structure_present": false,
      "toc_validity": "absent", "toc_kind": [], "builtin_toc_raw": null,
      "has_page_toc_links": false, "has_visual_toc": true,
      "book": {
        "book_name": "示例书名", "subtitle": null,
        "book_name_en": null, "original_title": null,
        "author": "张三 / 李四",
        "contributors": [
          {"name": "张三", "name_raw": "张三", "role": "author", "order": 1},
          {"name": "李四", "name_raw": "李四 译", "role": "translator", "order": 2}
        ],
        "publisher": "示例出版社",
        "publish_date": "2011-06", "publish_date_precision": "month",
        "publish_date_raw": "2011年6月",
        "edition": "第2版", "printing": "第3次印刷", "printing_date": "2013-08",
        "languages": ["zh-Hans"], "original_language": "en",
        "cip_number": "CIP核字(2011)第123456号", "cip_raw": "…OCR 原文…",
        "isbn": "9787xxxxxxxxx", "isbn_10": null, "isbn_13": "9787xxxxxxxxx",
        "isbn_cn": "9787xxxxxxxxx",
        "identifiers": [
          {"kind": "isbn13", "raw": "978-7-xxx-xxxxx-x", "normalized": "9787xxxxxxxxx",
           "valid": true, "role": "current_edition", "adopted": true,
           "evidence_refs": ["ev:page-0004#bbox=120,300,480,330"]},
          {"kind": "isbn13", "raw": "9780xxxxxxxxx", "normalized": "9780xxxxxxxxx",
           "valid": true, "role": "original_edition", "adopted": false,
           "evidence_refs": ["ev:page-0004#bbox=120,340,480,368"]}
        ],
        "public_price": {"amount": "68.00", "currency": "CNY", "raw": "定价：68.00元", "scope": "single_volume"},
        "original_price": null,
        "subject_class": [{"scheme": "clc", "code": "TP311.5", "label": null, "source": "cip"}],
        "series": null, "volume_title": null, "volume_number": null,
        "binding": "平装", "publication_format": "纸质版"
      },
      "field_provenance": {
        "publisher": {
          "adopted": {"value": "示例出版社", "source": "page_evidence",
                      "provider": "tesseract", "confidence": 88.0,
                      "evidence_refs": ["ev:page-0004#bbox=100,420,400,450"],
                      "rule_id": "META-PUB-02", "scoring_version": "1"},
          "candidates": [
            {"value": "示例出版社（第2版）", "source": "authoritative_bib",
             "provider": "google_books", "confidence": 74.0,
             "evidence_refs": ["net:google_books:volume/abc123"]}
          ],
          "conflict": false, "locked_by_human": false, "reason": "RULE META-PUB-02 页面证据优先于书目候选"
        }
      },
      "metadata_sources": [
        {"provider": "google_books", "provider_record_id": "abc123",
         "edition_level": 1, "fetched_at": "2026-09-08T22:10:00+08:00",
         "url": "https://www.googleapis.com/books/v1/volumes/abc123",
         "match_score": 92.0, "status": "adopted"}
      ],
      "match_status": "matched", "match_confidence": 92.0,
      "tags": {"auto": ["scanned", "lang_zh", "has_cip", "has_generated_toc"], "user": ["工作参考"]},
      "quality": "清晰度良好/完整性未知",
      "quality_flags": ["clarity_ok"],
      "quality_dimensions": {
        "clarity": {"verdict": "ok", "score": 82.0, "signals": {"median_short_edge_px": 2480, "blur_ratio": 0.03}},
        "completeness": {"verdict": "unknown", "score": null, "signals": {"label_sequence_breaks": 0, "checked_pages": 412}},
        "page_order": {"verdict": "ok", "score": 95.0, "signals": {"non_monotonic_runs": 0}}
      },
      "completeness_status": "unknown",
      "bookmarks": {
        "ai_generated_toc": true,
        "bookmark_status": "completed",
        "generated_artifact_id": "art-7f2a…",
        "output_path": "…/example.a1b2c3d4e5f6.bookmarked.pdf",
        "output_resource_id": "file:sha256:<digest2>",
        "bookmark_count": 84,
        "bookmark_coverage": {"selected": 1.0, "all_detected": 0.96},
        "toc_json_path": "…/toc.json", "page_map_json_path": "…/page_map.json",
        "review_report_path": "…/review.md",
        "source_resource_id": "file:sha256:<digest>",
        "source_hash": "<digest>", "config_hash": "<cfg>",
        "artifact_availability": "available"
      },
      "review_status": "confirmed", "processing_status": "completed_with_review",
      "stages": {"discover": "done", "identify": "done", "ocr_meta": "done",
                 "bib_enrich": "done", "toc_parse": "done", "apply": "done"},
      "created_at": "2026-09-01T10:00:00+08:00",
      "updated_at": "2026-09-09T00:02:20+08:00"
    }
  ],
  "derived_relations": [
    {"artifact_resource_id": "file:sha256:<digest2>",
     "derived_from_resource_id": "file:sha256:<digest>", "artifact_type": "bookmarked_pdf"}
  ],
  "review_events": [
    {"event_id": 12, "resource_id": "file:sha256:<digest>", "scope": "field",
     "target_key": "publisher", "action": "confirm",
     "before_json": null, "after_json": "\"示例出版社\"",
     "operator": "jimmy", "created_at": "2026-09-08T23:40:00+08:00"}
  ],
  "evidence_index": [
    {"ref": "ev:page-0004", "path": "books/a1b2c3d4e5f6-示例书名/evidence/page-0004.png",
     "sha256": "<d>", "bytes": 482913}
  ],
  "path_errors": [],
  "counts": {"paths": 1042, "unique_resources": 1007, "exact_duplicates": 35}
}
```

要点：

- `evidence_index` 使证据为独立文件的事实显式化（10.1“不声称一个 JSON 自带所有二进制证据”）。
- TXT 资源额外携带 `txt_probe` 对象（`encoding`、`encoding_source`、`encoding_confidence`、`byte_count`、`char_count`、`decode_error_count`、`decode_status`、`candidates[]`），对应 `txt_probes` 表；未确定编码时 `encoding=null`，不得写 `"unknown"`（需求 5.2、6.2）。
- `quality_dimensions` 中 `clarity.signals` 只在能取到可信页面物理尺寸时给出 `dpi_estimate`，否则该键为 `null`（ALG-19，需求 6.6）。
- `review_events` 与 `field_provenance` 必须包含在快照中，否则不满足“可恢复”（10.1）。
- 字段与数组顺序固定：资源按 `resource_id` 升序，`local_paths` 按 `(root_id, relative_path)`，`identifiers` 按 `(kind, normalized, raw)`，`candidates` 按 `(source 序数, provider, value 的规范 JSON)`。

### 6.4 `toc.json`

以需求 12.2 的结构为基线，补充必需字段：

```json
{
  "schema_version": "1.0",
  "analysis_version": 1,
  "analysis_id": "an-3f9c1a",
  "generated_at": "2026-09-09T00:02:25+08:00",
  "tool": {"name": "ebkit", "version": "1.0.0", "scoring_version": "1"},
  "config_hash": "<cfg>",
  "source": {
    "resource_id": "file:sha256:<digest>",
    "path": "./book.pdf",
    "source_hash": "<digest>",
    "pdf_page_count": 200,
    "book_type": "scan_pdf",
    "text_layer_status": "none"
  },
  "page_number_base": 1,
  "coordinate_convention": {
    "unit": "pt", "origin": "page_top_left",
    "space": "rotated_visible", "reference_box": "CropBox"
  },
  "toc_search": {
    "mode": "auto", "scanned_ranges": [[1, 40], [191, 200]],
    "budget_exhausted": false,
    "candidate_sets": [
      {"set_id": "brief", "pages": [5, 6], "kind": "brief_toc", "score": 91.0, "selected": false},
      {"set_id": "detail", "pages": [7, 8, 9], "kind": "detailed_toc", "score": 96.0, "selected": true}
    ]
  },
  "toc_physical_pages": [7, 8, 9],
  "numbering_domains": [
    {"domain_id": "frontmatter", "label": "前言", "style": "roman_lower"},
    {"domain_id": "main", "label": "正文", "style": "arabic"}
  ],
  "entries": [
    {
      "entry_id": "toc-0001", "parent_id": null, "order_no": 1, "level": 1,
      "number_raw": "第五章", "title_raw": "第五章 示例章节", "title": "示例章节",
      "line_raw": "第五章 示例章节 …………… 81",
      "printed_page": {"raw": "81", "style": "arabic", "value": 81,
                       "prefix": null, "numbering_domain": "main",
                       "domain_candidates": ["main"], "range_end": null},
      "target": {"pdf_page": 95, "page_region": "full", "position": null,
                 "mapping_method": "inferred_segment", "segment_id": "main_segment_3",
                 "candidate_targets": [95],
                 "evidence_refs": ["ev:anchor-81", "ev:heading-95"]},
      "source_page": 7,
      "source_bbox": {"x": 96.0, "y": 320.5, "w": 380.0, "h": 16.0},
      "confidence": {"title": 96, "level": 95, "mapping": 98, "combined": 95,
                     "explanation": ["TITLE-R3 点引导线对齐", "MAP-S2 段内 3 锚点一致"]},
      "human_confirmed": false, "review_status": "not_needed", "issues": []
    }
  ],
  "statistics": {"entries_total": 84, "entries_resolved": 84,
                 "entries_unresolved": 0, "entries_rejected": 0,
                 "levels_present": [1, 2, 3],
                 "coverage_selected": 1.0, "coverage_all_detected": 0.96},
  "status": "ready"
}
```

`status ∈ {ready, needs_review, partial_ready, toc_not_found, search_incomplete, unsupported}`。`toc_not_found` 与 `search_incomplete` 必须同时给出 `toc_search.scanned_ranges` 与 `budget_exhausted`（需求 7.3）。

### 6.5 `page_map.json`

```json
{
  "schema_version": "1.0",
  "analysis_id": "an-3f9c1a",
  "source": {"resource_id": "file:sha256:<digest>", "pdf_page_count": 200},
  "page_number_base": 1,
  "scan": {"mode": "full", "scanned_ranges": [[1, 200]], "unscanned_ranges": [],
           "regions": ["header", "footer_left", "footer_center", "footer_right"],
           "render_dpi": 200, "retry_dpi": 300},
  "domains": [{"domain_id": "frontmatter", "style": "roman_lower"},
              {"domain_id": "main", "style": "arabic"},
              {"domain_id": "insert_1", "style": "unknown"}],
  "segments": [
    {"segment_id": "main_segment_1", "domain_id": "main", "style": "arabic",
     "printed_range": [1, 50], "physical_range": [15, 64], "offset": 14,
     "anchors": [15, 40, 64], "anchor_count": 3, "source": "auto",
     "confidence": 97.0, "anomalies": []},
    {"segment_id": "main_segment_2", "domain_id": "main", "style": "arabic",
     "printed_range": [51, 79], "physical_range": [66, 94], "offset": 15,
     "anchors": [66, 80, 94], "anchor_count": 3, "source": "auto",
     "confidence": 96.0, "anomalies": ["unnumbered_insert_before"]},
    {"segment_id": "main_segment_3", "domain_id": "main", "style": "arabic",
     "printed_range": [81, 186], "physical_range": [95, 200], "offset": 14,
     "anchors": [95, 140, 200], "anchor_count": 3, "source": "auto",
     "confidence": 95.0, "anomalies": ["missing_printed_page:80"]}
  ],
  "_note_observations": "示例为节选；实际文件必须逐页覆盖 1..pdf_page_count",
  "observations": [
    {"pdf_page": 1, "page_region": "full", "printed_label_raw": null,
     "label_style": "unknown", "label_value": null, "domain_id": null,
     "observation_status": "unnumbered", "method": "direct_ocr",
     "confidence": null, "evidence_refs": ["ev:page-0001"], "candidates": []},
    {"pdf_page": 64, "page_region": "full", "printed_label_raw": "50",
     "label_style": "arabic", "label_value": 50, "domain_id": "main",
     "segment_id": "main_segment_1", "observation_status": "observed",
     "method": "direct_ocr", "confidence": 96.0,
     "evidence_refs": ["ev:page-0064#bbox=270,742,300,756"],
     "candidates": [{"raw": "50", "style": "arabic", "value": 50, "score": 96.0}]}
  ],
  "reverse_index": [
    {"domain_id": "main", "style": "arabic", "label_value": 81,
     "targets": [{"pdf_page": 95, "page_region": "full", "method": "inferred_segment",
                  "confidence": 95.0}]},
    {"domain_id": "main", "style": "arabic", "label_value": 80,
     "targets": [], "resolution": "missing_page"}
  ],
  "anomalies": [
    {"kind": "missing_printed_page", "domain_id": "main", "label_value": 80,
     "evidence_refs": ["ev:page-0094", "ev:page-0095"]},
    {"kind": "unnumbered_insert", "physical_range": [65, 65], "evidence_refs": ["ev:page-0065"]}
  ],
  "coverage": {"observed": 174, "unnumbered": 22, "unreadable": 3,
               "ambiguous": 1, "not_scanned": 0}
}
```

硬约束：`observations` 必须覆盖 `1..pdf_page_count` 的每个 `pdf_page`（8.1），导出前由 `validate_full_coverage()` 断言；缺任何一页即 `ERR_PAGEMAP_INCOMPLETE`，不允许导出。推断值只出现在 `segments`/`reverse_index`，不得写回 `observations.printed_label_raw`（8.1）。

### 6.6 证据引用与 `evidence/`

`evidence_ref` 语法：

```
ev:page-<pdf_page:04d>[#bbox=x,y,w,h][@region=<region>]   页图/页内区域证据
ev:entry-<entry_id>                                        目录条目裁剪图
ev:anchor-<domain>-<label>                                 页码锚点裁剪图
ev:heading-<pdf_page:04d>                                  目标页标题证据
ev:manifest-<order:04d>                                    图片书册成员
net:<provider>:<record_id>                                 网络候选原始响应（缓存内）
hum:<review_event_id>                                      人工事件
ocr:<cache_key>                                            OCR 结果缓存
vis:<cache_key>                                            模型响应缓存
```

`evidence/` 中的图片为 PNG（灰度优先，`verification.render_dpi` 无关，固定 `evidence_dpi: 120` 可配置），文件名与 `ev:` 引用一一对应；`net:`/`ocr:`/`vis:`/`hum:` 只存于缓存与数据库，不复制到 `evidence/`，但 `evidence_index` 中给出其可解析位置。

### 6.7 `manifest.json`（书签分析的运行凭据）

包含：`source`（路径、`source_hash`、页数、打开方式、是否加密）、`config_hash` 与生效配置摘要（脱敏）、`tool/deps` 版本、`ocr/vision` 引擎与提示词版本、各阶段状态与耗时、预算使用量、`artifacts` 列表及其校验结果、`status`、`exit_reason`。用于 10.3.9 的“文件已发布但数据库未提交”对账恢复。

### 6.8 `review.json`

```json
{
  "schema_version": "1.0",
  "snapshot_id": "snap-…",
  "exported_at": "2026-09-09T00:02:25+08:00",
  "editable_contract": {
    "note": "只修改 value/decision 字段；不要修改 *_key、*_hash、record_version",
    "unset_semantics": "缺省键=不修改；显式 null=清空为未知（需求 9.3.2）"
  },
  "items": [
    {
      "item_id": "rv-0001",
      "severity": "blocking",
      "resource_id": "file:sha256:<digest>",
      "record_version": 7,
      "source_hash": "<digest>",
      "local_path": "/data/books/zh/example.pdf",
      "problem_code": "metadata_conflict",
      "problem_field": "isbn",
      "reason": "版权页含 2 个有效 ISBN，角色无法确定",
      "suggestion": "确认当前版 ISBN 或保持 null",
      "current": {"value": null, "source": null, "confidence": null},
      "candidates": [
        {"value": "9787xxxxxxxxx", "source": "page_evidence", "confidence": 88.0,
         "evidence_refs": ["ev:page-0004#bbox=120,300,480,330"], "role_guess": "current_edition"},
        {"value": "9780xxxxxxxxx", "source": "page_evidence", "confidence": 86.0,
         "evidence_refs": ["ev:page-0004#bbox=120,340,480,368"], "role_guess": "original_edition"}
      ],
      "decision": {"action": "unset", "value": null, "note": null}
    },
    {
      "item_id": "rv-0002",
      "severity": "blocking",
      "resource_id": "file:sha256:<digest>",
      "analysis_id": "an-3f9c1a",
      "entry_id": "toc-0042",
      "problem_code": "target_missing",
      "reason": "印刷页 80 在观察中缺失（94→95 跳号）",
      "evidence_refs": ["ev:page-0094", "ev:page-0095", "ev:entry-toc-0042"],
      "decision": {"action": "unset", "target": null, "note": null}
    }
  ],
  "summary": {"blocking": 2, "warning": 5, "info": 11}
}
```

`decision.action ∈ {none, set, unset, confirm, reject, exclude_resource, set_target, set_domain, add_anchor, set_toc_pages, set_level, set_parent}`。`severity ∈ {blocking, warning, info}`，排序键 `(severity, resource_id, problem_code, item_id)`（9.2 按严重程度排序）。

`review.md` 由同一数据渲染：按资源分组，每项给出问题、原因、建议、当前值、候选值、证据图相对链接与可粘贴的 JSON 片段。HTML 版本为同模板的可选输出（`review.html`），不引入 JS 依赖。

### 6.9 `summary.json` 与 `events.jsonl`

`summary.json` 必须分别给出（需求 14 末段）：

```json
{
  "run_id": "run-2026-09-09T00-02-25Z-7a1b",
  "tool": "metadata", "command": "scan",
  "started_at": "…", "finished_at": "…", "duration_ms": 1234567,
  "counts": {"paths_seen": 1042, "unique_resources": 1007, "exact_duplicate_paths": 35,
             "skipped": 18, "path_errors": 2},
  "stages": {
    "discover": {"done": 1007, "skipped": 0, "failed": 0, "not_run": 0},
    "ocr_meta": {"done": 640, "skipped": 350, "failed": 5, "not_run": 12, "review": 40},
    "bib_enrich": {"done": 300, "skipped": 700, "failed": 7, "not_run": 0,
                   "outcomes": {"ok": 260, "not_found": 33, "rate_limited": 5, "timeout": 2}}
  },
  "review": {"pending_resources": 40, "blocking_items": 12},
  "budgets": {"bib_request": {"used": 50, "limit": 50, "exhausted": true},
              "vision_call": {"used": 0, "limit": null}},
  "timings_ms": {"hash": 42000, "parse": 88000, "ocr": 910000, "network": 61000,
                 "mapping": 0, "write": 0},
  "artifacts": [], "exit_code": 3,
  "claims": {"network_completed": false, "reason": "budget_exceeded"}
}
```

`claims` 段落显式声明“未完成联网校验/未识别目录/仅部分生成”，禁止把这些计为完整成功（需求 14）。

`events.jsonl` 每行：`{ts, run_id, seq, severity, code, stage, resource_id, path, message, recoverable, detail{}}`。必须为下列情况产生事件（需求 14 末段）：正常发现、跳过（含原因）、扫描书册识别成功（含成员数与比例）、低置信度、每次网络调用结果、每次模型调用与用量、阶段开始/结束、锁等待、预算触顶、产物发布、验证结果。

## 7. 流水线阶段规格

### 7.1 阶段总表

每个阶段是一个 `Stage` 实现：`run(ctx, resource) -> StageOutcome`，具备幂等键、复用键、失败语义与预算归属。表中「复用键」= `(resource_id, stage, source_hash, config_digest[stage])`，命中 `stage_results` 且 `state=done` 时跳过（除 `runtime.stage_force` 指定）。

| # | 阶段 | 工具 | 输入 | 输出 | 失败语义 | 需求 |
| --- | --- | --- | --- | --- | --- | --- |
| S1 | `discover` | 元数据 | 根目录/文件/书册目录 | 候选对象列表、`skipped_objects`、`page_manifest` 草案 | 单路径失败仅记 `path_errors` | 4.1、4.2 |
| S2 | `identify` | 元数据 | 候选对象 | `resource_id`、`locations` upsert | 不可读→`path_errors`，不建资源 | 4.4 |
| S3 | `probe` | 元数据 | 资源 | 格式特征、加密状态、页数、几何、`format_mismatch` | `parse_error`，保留主记录 | D-05、6.2 |
| S4 | `classify` | 元数据 | S3 | `book_type`、`content_origin`、`text_layer_status`、`classification_confidence` | 无法判定→`unknown_pdf` + 复核 | 2.2、6.2 |
| S5 | `local_extract` | 元数据 | S3/S4 | 内置元数据、导航树与目标校验、TXT 探测、EPUB 结构 | 部分失败按字段记录 | 6.2 |
| S6 | `ocr_meta` | 元数据 | S4/S5 | 封面/版权/CIP 页 OCR 与结构化字段候选 | `ocr_unavailable/ocr_failed` → 保留已有 | 6.3、M-01…M-08 |
| S7 | `normalize` | 元数据 | S5/S6 | 规范化字段、ISBN/CIP 校验、`identifiers`、`field_provenance` | 规则失败→候选保留 | 5.1、6.4 |
| S8 | `bib_enrich` | 元数据 | S7 | `metadata_candidates`（原始+规范化） | 网络类错误独立标记，不影响其他阶段 | 6.5 |
| S9 | `version_match` | 元数据 | S7/S8 | `match_score`、硬冲突、字段合并结果 | 歧义→`ambiguous` + 复核 | 6.5、9.1 |
| S10 | `quality_tags` | 元数据 | S3–S9 | 三维质量、`quality_flags`、自动标签 | — | 6.6 |
| S11 | `persist` | 元数据 | S1–S10 | 单事务写库 | 事务回滚，重试 | 10.1 |
| S12 | `export` | 元数据 | 库 | `catalog.json`、`review.*`、`summary.json` | 原子提交 | 10.1、10.2 |
| B1 | `precheck` | 书签 | PDF | 适用性判定、锁、输出规划 | 跳过原因码 | 7.1 |
| B2 | `toc_locate` | 书签 | PDF | 目录候选集合与选定页 | `toc_not_found`/`search_incomplete` | 7.3 |
| B3 | `toc_parse` | 书签 | B2 | `TocEntry` 树（无目标） | 条目级 issue | 7.4 |
| B4 | `page_scan` | 书签 | PDF | 全书 `PageObservation` | 单页 `unreadable` 不中断 | 8.2 |
| B5 | `mapping` | 书签 | B3/B4 | 编号域、段、目标解析 | `mapping_ambiguous` 等 | 8.1–8.5 |
| B6 | `plan` | 书签 | B5 + 门槛 | 可写入条目集合、覆盖率、`toc.json`/`page_map.json` | 阻断则只出复核材料 | 7.5、9.1 |
| B7 | `apply` | 书签 | B6（+人工修订） | 临时 PDF | 写入失败→`failed` | 7.5、10.3 |
| B8 | `verify` | 书签 | B7 | 结构/书签/内容保持验证报告 | `verification_failed`，不发布 | 10.3.5–10.3.7 |
| B9 | `publish` | 书签 | B8 | 正式产物文件 | 冲突/磁盘满→保留检查点 | 10.3.8 |
| B10 | `commit` | 书签 | B9 | `artifacts`/`bookmark_states` 事务写入，置 `ai_generated_toc` | 中断→对账恢复 | 10.3.9 |

### 7.2 元数据工具编排（`ScanCatalogUseCase`）

```
open_run(run_id) → 写 jobs（含 config_snapshot 脱敏）
for batch in discover_stream(roots):                 # 流式，不预先收集全部
    parallel(io_workers)  : S2 identify（分块 hash）
    parallel(workers)     : S3 probe → S4 classify → S5 local_extract
    sequential-with-budget: S6 ocr_meta               # 受 ocr 预算与超时
    pure                  : S7 normalize
    budgeted-network      : S8 bib_enrich             # 受 max_requests_per_run
    pure                  : S9 version_match → S10 quality_tags
    db-writer             : S11 persist（单事务/资源）
    emit events + progress
after loop:
    S12 export（catalog.json / review.* / summary.json，原子提交）
    exit_code = aggregate(失败 > 待复核 > 完成)
```

规则：

- `--dry-run` 只执行 S1 + S3 的轻量探测（不 hash 全文、不 OCR、不联网、不写库），输出候选列表、分类依据、预计 OCR 页数与网络请求数（需求 12.1）。
- `--offline` 使 S8/S9 的网络部分状态为 `not_run`（不是 `failed`），`match_status=not_attempted`，`match_confidence=null`（9.1）。
- 网络预算耗尽：S8 剩余资源记 `budget_stopped` 并写入 `pending_enrich` 待办（6.5），`summary.claims.network_completed=false`。
- `resume --retry-failed`：只重放 `job_steps.state in (failed, interrupted, budget_stopped)` 的 `(resource, stage)`，其余走复用键跳过。

### 7.3 书签工具编排

```
analyze:  B1 → B2 → B3 → B4 → B5 → B6            # 产出 toc.json/page_map.json/review.*
apply:    load(toc.json[+review 修订]) → 校验(source_hash/config_hash/schema/门槛)
          → B7 → B8 → B9 → B10
run:      analyze;  if plan.writable: apply  else 输出复核材料并以退出码 3 结束
batch:    从 catalog.sqlite 选 eligible → 逐本 run（并行受限）→ 回写派生关系
```

`apply` 的入口校验（拒绝即 `ERR_REVIEW_VERSION_CONFLICT` / `ERR_SOURCE_CHANGED`）：

1. `toc.json.schema_version` 主版本匹配；`analysis_version` 存在。
2. `source.source_hash` 与当前源文件重算 hash 一致（严格模式全量重算；默认模式对 `apply` 强制全量重算，因为要发布产物）。
3. `config_hash` 与当前生效配置在 `plan/apply` 子集上一致；仅 `output_style` 变化时允许并记录 `style_only_change`。
4. 每个待写条目满足 `combined >= entry_accept` 且 `mapping >= mapping_accept`，或 `human_confirmed=true`（9.1）。
5. 完整模式下存在任何未解决条目/缺失目标→拒绝整本（7.5）。

### 7.4 阶段状态与检查点

`job_steps.checkpoint_json` 的最小内容：

| 阶段 | 检查点内容 |
| --- | --- |
| `identify` | 已完成 hash 的字节偏移（大文件分块续算不要求，但记录已完成成员数用于书册） |
| `ocr_meta` | 已识别页集合、剩余预算 |
| `bib_enrich` | 已查询 provider/查询键、退避状态 |
| `page_scan` | 已完成页区间、未扫描区间、`retry_dpi` 升级页集合 |
| `mapping` | 已确认锚点、已建段 |
| `apply/publish` | 临时文件路径、目标名、是否已 link |

`interrupted`（SIGINT/SIGTERM）：捕获信号 → 停止取新任务 → 当前阶段写检查点 → 刷新事件与库 → 退出码 130（需求 12.1）。不得在信号处理中删除已发布产物。

## 8. 算法规格

以下算法均为纯函数（输入显式、无隐藏 I/O），位于 `core/`，可单测。每个算法给出：目的、输入、步骤、输出、拒绝条件、需求映射。

### ALG-01 路径规范化与别名判定

目的：D-04、7.1（输出与源不得同一对象，含符号/硬链接别名）。

```python
def canonical_key(path: Path) -> str:
    p = Path(os.path.abspath(path))
    p = Path(os.path.normpath(p))
    s = unicodedata.normalize("NFC", str(p))
    if platform in ("windows", "darwin_default"):   # 大小写不敏感文件系统
        s = s.casefold()
    return s

def same_object(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(strict=False), b.resolve(strict=False)     # 解析符号链接
    if canonical_key(ra) == canonical_key(rb): return True
    try:
        sa, sb = os.stat(a), os.stat(b)
        return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)   # 硬链接
    except OSError:
        return False
```

`same_object(src, dst)` 为真 → `ERR_OUTPUT_CONFLICT`，拒绝写入。目录包含判定用 `resolve()` 后的 `is_relative_to`。

### ALG-02 遍历与循环防护（D-01…D-07）

步骤：

1. 输入分三类：`roots`（递归）、`files`（显式单文件，绕过大小/数量启发式）、`bundles`（显式书册目录）。
2. `os.scandir` 深度优先；`follow_symlinks=false` 时 `entry.is_dir(follow_symlinks=False)`。启用跟随时维护 `visited: set[(st_dev, st_ino)]`，重复即跳过并记 `symlink_loop`。
3. 排除判定顺序：`exclude_globs` → 输出/工作/缓存/临时目录与已登记产物路径（由 `output.directory`、`output.database`、`.locks/`、`.tmp/`、`artifacts.output_path` 自动加入排除集，D-03、A-24）→ `include_globs`（若非空）→ 扩展名（`suffix.lower()`）→ 大小门槛。生效的完整排除集合（含自动追加项）写入 `jobs.config_snapshot_json.effective_excludes`，使排除规则进入运行配置快照（D-03）。每次跳过写 `skipped_objects(path, kind, reason)`。
4. 目录进入前先做书册判定（ALG-03）；判定为书册则消费清单成员，但仍继续遍历该目录中的非成员对象（PDF/EPUB/TXT、未消费子目录）——实现为“成员集合从后续文件枚举中扣除”，而不是跳过整个目录（4.2）。
5. 生成器输出 `Candidate(kind, path, hints)`，流式交给 S2，避免先收集全库（13.2）。
6. 每个 `Candidate` 产出前记录 `mtime_ns + size`；S2 完成 hash 后复查，变化则标 `source_changed` 并重排队一次（D-07），第二次仍变化则跳过并复核。

### ALG-03 扫描图片书册判定（4.2）

输入：目录 `d` 的直接子项、配置 `scan_folder`。

```
members      = [f for f in direct_files(d) if ext(f) in image_extensions]
sidecars     = {系统杂项: .DS_Store, Thumbs.db, desktop.ini, @eaDir, .picasa.ini,
                本工具侧车: *.ebkit.json, *.ebook.yaml, evidence/*}
counted      = [f for f in direct_files(d) if f not in sidecars]     # 其他 PDF/EPUB/TXT 计入分母
image_count  = len(members)
ratio        = image_count / max(len(counted), 1)
decodable    = 抽样 min(10, image_count) 张探测解码成功数
child_bundles= [c for c in direct_dirs(d) if is_bundle_candidate(c)]  # 递归先判子目录
```

判定：

| 条件 | 结果 |
| --- | --- |
| `d` 命中 `force_exclude` | 不作为书册，成员正常按图片文件被忽略（图片本身不是独立资源） |
| `d` 命中 `force_accept` | 书册，`classification_confidence=100`，`origin=forced` |
| 存在 `member_manifest` 且覆盖 `d` | 按清单取成员、页序、卷册范围与忽略文件（清单优先于自动排序） |
| `child_bundles` 非空 | 子目录各自作为独立候选书册；`d` 自身若仍满足门槛，标 `bundle_nesting_ambiguous` 并进入复核，不自动合并分册（4.2） |
| `image_count >= min_image_count and ratio >= image_ratio_min and decodable >= 1` | 书册 |
| 其他 | 非书册；若 `image_count >= 3` 记 `skipped(reason=below_bundle_threshold)` |

置信度：

```
score = 100
score -= 25 * clamp((min_image_count - image_count) / min_image_count, 0, 1)      # 数量接近门槛
score -= 40 * clamp((image_ratio_min - ratio) / max(image_ratio_min, 1e-6), 0, 1)  # 比例接近门槛
score -= 15 if 目录名命中 相册/壁纸/photos/screenshots/wallpaper 词表 else 0
score -= 10 if 图片尺寸中位数短边 < 800 px else 0
score -= 10 if 文件名无数字序列规律 else 0
if score < 70: flag needs_review（分类置信度低）
```

### ALG-04 图片顺序（4.3）

```python
def natural_key(name: str) -> tuple:
    s = unicodedata.normalize("NFC", name)
    parts = re.split(r"(\d+)", s)
    key = []
    for i, p in enumerate(parts):
        if i % 2 == 1:
            key.append((0, int(p), len(p)))      # 数值优先；len 用于 007 与 7 的稳定区分
        else:
            key.append((1, p.casefold(), p))     # 大小写不敏感为主序，原串为决胜
    return tuple(key)
# 最终排序：sorted(files, key=lambda f: (natural_key(f.name), f.name))  → 稳定且确定
```

异常信号（写 `quality_flags` 并按 4.3.4 复核，不按 mtime 猜测）：`gap_in_numbering`、`duplicate_sequence_number`、`mixed_prefix`、`sort_conflict`（去掉数字后前缀不一致）、`duplicate_image_content`（同目录内相同 sha256，保留在序列中并报警，不去重）。

### ALG-05 内容身份（`IDSPEC v1`，4.4）

单文件：

```
digest = sha256(file bytes, chunk = 8 MiB)
resource_id = "file:sha256:" + hexdigest
```

图片书册：

```
canonical = "IDSPEC/1\nbundle\n" + "\n".join(
    f"{item.order}\t{item.sha256}\t{item.byte_size}" for item in manifest_sorted_by_order
) + "\n"
resource_id = "bundle:sha256:" + sha256(canonical.encode("utf-8")).hexdigest()
```

约束：

- 根路径、目录名、文件名均不进入 hash（重命名不改 ID）；顺序号进入（改序即改 ID）——满足 A-03。
- 任一成员 `sha256` 为 `None`（不可读）→ 不计算书册 ID，改写 `path_errors` 并标记 `bundle_incomplete`，不制造伪 ID（4.4）。
- 非成员杂项文件不计入 hash 与 `file_size`（4.4）。
- 快速检查：`(size, mtime_ns, file_id)` 三元组匹配 `resource_locations.fast_*` 时视为“未发现变化”，`hash_check_mode=fast_then_verify_changed` 下跳过重算；`strict` 模式与 `apply` 前一律全量重算（4.4、7.3）。

迁移/副本判定：

| 观察 | 处理 |
| --- | --- |
| 新路径 hash 命中已有 `resource_id` | 追加 `resource_locations`（副本或迁移）；旧路径消失则 `path_history(change_kind=moved)` |
| 旧路径存在但 hash 变化 | 生成新 `resource_id`；旧记录保留，写 `path_history(change_kind=content_changed)`；新资源不继承旧书签映射（10.4） |
| 旧路径消失、无新 hash 命中 | `resource_locations.status=missing`，不删记录 |

### ALG-06 PDF 形态分类（6.2、A-06）

抽样：页数 `N`，样本页集合 `P = sorted(set([1, 2, 3] + 均匀取 min(24, N) 页 + [N-1, N]))`，全部 1-based。

每页计算：

```
text_chars      = len(extract_text(p, "plain").strip())
text_area_ratio = 文本块面积并集 / CropBox 面积
img_cover_ratio = 图像绘制区域并集 / CropBox 面积
full_page_image = 存在单幅图像覆盖 >= 0.85 页面
garbled_ratio   = 不可映射字形/替换符占比（U+FFFD、私用区、无 ToUnicode 的比例）
```

页级判定（规则 ID `CLS-P0…P5`，实现见 `core/classify/pdf_shape.py`）：

| 条件 | 页类型 | 规则 ID |
| --- | --- | --- |
| 该页解析失败 | `unreadable`（不计入任何分母） | `CLS-P0-unreadable` |
| `full_page_image and text_chars < 20` | `image_only` | `CLS-P1` |
| `full_page_image and text_chars >= 20` | `image_with_text`（疑似 OCR 层） | `CLS-P2` |
| `not full_page_image and text_area_ratio >= 0.02 and garbled_ratio < 0.2` | `text_native` | `CLS-P3` |
| `text_chars == 0 and img_cover_ratio < 0.2` | `blank` | `CLS-P4` |
| 其他 | `mixed_page` | `CLS-P5` |

`full_page_image` 的判定放在领域层（阈值不得散落到适配器，规格 9.2）：取
`max(largest_image_cover_ratio, img_cover_ratio) >= 0.85`，后者用于把整页切成
上下多条图像的扫描页也算作整页图像。

书级判定（`blank` 与 `unreadable` 页不计入分母）：

| 顺序 | 条件 | `book_type` / `content_origin` | 置信度 | 规则 ID |
| --- | --- | --- | --- | --- |
| 0 | 首/末 `cover_window_pages`(=2) 页中形态为整页图像的页 → 作为封面/封底移出分母（见下方校准说明）；移出后有效样本 < 3 时撤销并标 `cover_exclusion_reverted` | — | — | `CLS-D0` |
| 1 | `image_only + image_with_text >= 0.9` | `scan_pdf` / `scan` | `60 + 40 × 比例` | `CLS-D1` |
| 2 | `text_native >= 0.9` | `native_pdf` / `native` | 同上 | `CLS-D2` |
| 3 | 两者均 `>= 0.15` | `mixed_pdf` / `mixed` | ≤80，必然复核 | `CLS-D3` |
| 4 | 有效样本 < 3 或全部解析失败 | `unknown_pdf` / `unknown` | `null` | `CLS-D4` |
| 5 | 主导侧落在 `[0.6, 0.9)`（多为大量 `mixed_page`） | 主导侧类型 | `45 + 25 × 主导比例`，上限 80，强制复核并标 `classification_uncertain` | `CLS-D5` |
| 6 | 无任何主导 | `unknown_pdf` / `unknown` | `null` | `CLS-D6` |

`CLS-D5` 是对需求 2.2「避免强制二选一」的落实：不把弱主导伪装成高可信结论，也不
直接丢成 `unknown`，而是给低置信度结论 + 强制人工复核。

**`CLS-D0` 的校准依据（真实语料）**：绝大多数原生电子书带一张整页图像封面（常
还有封底），而抽样必然包含首尾页，于是「原生页占比」被压到 0.9 以下。实测 21 本
真实藏书时，有 5 本正常原生书因此落入 `CLS-D5` 弱主导并要求复核。把首/末页的整页
图像移出分母后，这 5 本回到 `CLS-D2`（置信度 97–100），待复核数从 7 降到 1（唯一
剩下的是真正图文混排的画册）。正文中的整页图像一律保留在分母内，被移出的页号写入
`excluded_cover_pages`，全量计数保留在 `kind_counts_all`（证据不丢，G-02）。

`text_layer_status` 独立判定（`CLS-T*`），与 `book_type` 解耦（需求 2.2、6.2）：

| 条件 | 结果 | 规则 ID |
| --- | --- | --- |
| 无任何可读页 | `unknown` | `CLS-T0` |
| 所有可读页 `text_chars == 0` | `none` | `CLS-T1` |
| 含文本页的平均 `garbled_ratio >= 0.2` | `unusable` | `CLS-T2` |
| `text_native >= 0.9` | `native` | `CLS-T3` |
| `image_with_text >= 0.9` | `ocr` | `CLS-T4` |
| 两侧均 `>= 0.15` | `mixed` | `CLS-T5` |
| `text_native >= 0.15` 且 `image_with_text == 0` | `native` | `CLS-T6` |
| `image_with_text >= 0.15` 且 `text_native == 0` | `ocr` | `CLS-T7` |
| 有文本但任一侧都未达 `0.15` | `mixed`（标 sparse-text） | `CLS-T9` |

`CLS-T6/T7` 必须达到 `mixed_min_ratio` 才能作为部分结论：实测中一本 1252 页的扫描
书里只有 1 个抽样页是原生文本页（占 3.4%），早期实现据此把全书文本层判成 `native`，
等于用一页代表全书。现在这种情况落到 `CLS-T9 → mixed`。

硬约束：不得因存在文本判为 `native_pdf`（需求 6.2），分类只用上表；权限禁止提取
文本时页记为 `unreadable`（`text_extraction_not_permitted`），书级落到 `unknown_pdf`
并标 `restricted_permissions`，不得记为「没有文本」（G-03）。

### ALG-07 ISBN / CIP 规范化与候选生成（6.4）

```python
CONFUSION = {"O":"0","o":"0","D":"0","Q":"0","I":"1","l":"1","|":"1",
             "S":"5","s":"5","B":"8","Z":"2","G":"6","T":"7"}

def normalize_isbn_raw(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)          # 全角→半角
    s = re.sub(r"[\s\-‐-―_·．.]", "", s)
    return s.upper()

def isbn13_check(d: str) -> bool:
    return len(d) == 13 and d.isdigit() and \
        (sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(d)) % 10) == 0

def isbn10_check(d: str) -> bool:
    if len(d) != 10 or not re.fullmatch(r"\d{9}[\dX]", d): return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(d))
    return total % 11 == 0

def isbn10_to_13(d: str) -> str:      # 只此方向；979 前缀不可反向（R5）
    core = "978" + d[:9]
    check = (10 - sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)
```

候选生成：对 OCR 文本行，先直接取 `normalize_isbn_raw` 后长度 10/13 的数字串；不通过校验位时，对最多 2 个字符尝试 `CONFUSION` 替换（组合上限 64，超出即放弃），生成 `valid=true` 的候选，但 `confidence` 上限 `min(原 OCR 分数, 85)` 且必须携带页面证据；仅凭校验位通过不得直接采纳（6.4.3）。

CIP：正则 `(?:CIP)?\s*(?:数据)?核字\s*[（(]?(\d{4})[）)]?\s*第?\s*([0-9]{4,8})\s*号?`。必须保留年度与序号；出版年不得回填 CIP 年度（6.4.5）。只提取到疑似串（缺年度或缺序号）→ `cip_verified=null` 且标 `unverified`。

版本归属（6.4.6）：在版权页文本上做角色判定，规则表 `ISBN-ROLE-01..09`，例如同行/前一行出现「原书号/Original ISBN/英文原版」→ `original_edition`；「全套/共 N 册」→ `set`；「精装/平装」→ 对应；「本书号/中文版」→ `current_edition`。无规则命中且存在多个有效 ISBN → `isbn=null`、`identifier_unresolved`... 但注意：`no_identifier` 仅在规定范围内 OCR 已执行且未找到任何有效 ISBN/CIP 时使用；OCR 未执行/失败一律 `identifier_unresolved`（6.4.8）。

### ALG-08 网络候选匹配评分（6.5、9.1）

前置：候选必须 `edition_level=1`；`edition_level=0` 直接 `status=rejected(reason=work_level_only)`。

字段相似度（各自 0–1）：

| 字段 | 方法 |
| --- | --- |
| 标题 | 规范化（NFKC、简繁折叠 via OpenCC 表或内置映射、去标点空白、去副标题后再单独比较副标题）后 `token_set_ratio` 与字符级 `SequenceMatcher` 取较大者 |
| 作者 | 姓名分词 + 顺序无关集合匹配；中文姓名允许「姓+名」拼接差异；译者不与作者混算 |
| 出版社 | 规范化 + 别名表（「机械工业出版社」/「机工社」） |
| 出版年 | `1 - min(|Δ年|, 5)/5` |
| 版次/印次 | 抽取序数比较，缺失记 `unknown`（不计分、不惩罚） |
| 卷次 | 抽取数字/上下册，缺一方为 `unknown` |
| 语言 | 精确比较主语言子标签 |
| ISBN | 完全相等=1；不同=硬冲突 |

得分：

```
weights = {title:0.30, author:0.22, publisher:0.12, year:0.10,
           edition:0.08, volume:0.08, language:0.10}
present = 有双方可比值的字段
raw   = Σ(w_f * sim_f for f in present)
score = 100 * raw / Σ(w_f for f in present)
# 硬约束：不得因缺字段而重新归一化到满分（9.1）
if Σ(w_f for f in present) < 0.55: score = min(score, 70); flag insufficient_evidence
if 仅标题可比:                     score = min(score, 55); flag title_only
if ISBN 双方均有且相等:            score = max(score, 92)
```

硬冲突（`hard_conflict`，任一命中即 `score = min(score, 59)` 且必须复核，不得自动采纳）：ISBN 不同且双方均已校验；语言主标签不同；卷次不同；版次明确不同；`set` 与 `single_volume` 不同；译本与原版（`original_language` 与 `languages` 关系矛盾）。

采纳判定：

```
sorted_candidates by score desc
if top.score >= metadata_auto_accept and (top.score - second.score) >= candidate_gap_min
   and not hard_conflict and 本地证据充分(至少 2 个 present 字段来自 page_evidence 或有效 ISBN):
       status = adopted;      match_status = matched
elif top.score >= metadata_review_min: status = review; match_status = ambiguous
else:                                  status = rejected; match_status = rejected
无候选：match_status = not_found，match_confidence = null
未查询/失败：match_status = not_attempted/unavailable，match_confidence = null      # 9.1
```

字段级合并：对每个字段，按 `ProvenanceSource` 序数取最高优先来源；同优先级多值且不等 → `conflict=true`，`adopted=None`（保守合并），并生成复核项。`page_count_declared` 只接受网络值；`public_price` 仅当来源语义为「定价/list price/定價」时采纳，`市场价/售价/二手/折扣` 词表命中即拒绝（6.5）。

### ALG-09 目录页定位（7.3）

搜索区间规划：

```
ranges = explicit_physical_ranges or []
if not ranges:
    ranges = [ (1, min(initial_front_pages, N)) ,
               (max(1, N - initial_back_pages + 1), N) ]
    if 未命中 and expand_to_full_document and 预算允许: ranges += 剩余区间（分批）
scanned_ranges 累积记录；预算用尽 → status = search_incomplete（不得说“没有目录”）
```

页面打分（0–100，规则 ID `TOCP-*`）：

| 信号 | 分值 | 说明 |
| --- | --- | --- |
| 标题命中「目录/目 录/Contents/Table of Contents/CONTENTS/總目/总目录」 | +30 | 位置在页面上 1/3 加满，否则 +15 |
| 行尾数字比例 `r_num`（含点引导线行） | +35 × clamp(r_num/0.6,0,1) | 至少 4 行 |
| 点引导线/多空格对齐行比例 | +15 | `\.{3,}|·{3,}|…{2,}|\s{4,}\d+$` |
| 页码列 x 坐标聚集（标准差小） | +10 | 需要 bbox |
| 层级前缀模式命中（章/节/数字多级） | +10 | 用 `toc_pattern.rules` |
| 与前一页布局连续（同列位置、条目续行） | +10 | 用于续页合并 |
| 负：正文段落特征（长句、无行尾数字、标点密度高） | −25 | |
| 负：命中排除词表 | −40 | 「参考文献/References/Bibliography/索引/Index/图表清单/List of Figures/习题/练习/书目广告/新书推荐」且行尾数字比例 < 0.5 |
| 负：行尾数字为年份或页码超出 `N` | −20 | 参考文献常见 |

接受：`score >= toc_page_accept(90)` 且通过布局校验（≥6 个条目候选、页码单调非严格上升占比 ≥0.7）。仅有「目录」字样不足以接受（7.3）。

连续页合并：从种子页向后扩展，续页无需重复标题；允许中间 1 页空白（`blank` 页）；扩展终止条件为出现正文特征或条目连续性中断（页码序列大幅回退且非「简目→详目」切换）。

候选集合分类：`brief_toc`（条目数少、层级 ≤1、页码跨度覆盖全书）、`detailed_toc`（条目数多、层级 ≥2）、`part_toc`（覆盖单篇/单册）、`bilingual_toc`。选择规则：优先覆盖全书且结构更完整的 `detailed_toc`；`part_toc` 集合仅在覆盖互补且无重复章节时才允许合并（默认不合并，需 `toc_search.merge_part_tocs: true`）。全部候选保留在 `toc.json.toc_search.candidate_sets`（7.3）。

### ALG-10 目录条目结构化（7.4）

输入：选定目录页的文字（原生文本或 OCR words+bbox）。

1. **行重建**：按 y 聚类（阈值 = 中位字高 × 0.6），行内按 x 排序。
2. **分列检测**：对页面 x 直方图做谷点检测；若存在显著空白带（宽度 > 页宽 5% 且跨 ≥60% 行）且两侧各自有行尾数字，判为多列，按「左列全部行 → 右列全部行」的阅读顺序输出（7.4：禁止左列标题配右列页码）。竖排/RTL 版式检测到即标 `unsupported_layout_risk` 并转人工（P1 范围）。
3. **页码剥离**：行尾匹配 `PAGE_TAIL = r"(?:[.·…\s]{2,})?([ivxlcdmIVXLCDMⅠ-Ⅻ]+|\d+|[〇一二三四五六七八九十百千]+|[A-Z]-?\d+)(?:\s*[-–—~]\s*(\d+))?$"`；命中则 `printed_raw` = 组1，`range_end` = 组2。行尾无数字时，向下最多 2 行寻找「页码独占行」，并要求 x 位置与本页页码列一致。
4. **续行合并**：无页码且下一行有页码、且本行缩进与下一行一致/更小、且本行不匹配任何层级正则 → 合并标题（长标题换行）。跨页续行同理（尾行无页码 + 次页首行无编号前缀）。
5. **编号与层级**：按 `toc_pattern.rules` 的 `priority` 降序匹配（更具体者先），命中即得 `level` 与 `number_raw`。未命中任何规则的条目进入 `layout_fallback`：用缩进量（bbox.x 相对该页最小 x 的分箱）+ 字号（若可得）+ 相邻结构推断层级，标 `level_inferred`；不得因不匹配正则而丢弃条目（7.4）。
6. **父子挂接**：栈式挂接（当前 level > 栈顶 → 子；相等 → 兄弟；更小 → 回退）。跨级（如 1→3）标 `illegal_level_jump`，实现上补虚拟父节点仅在展示层，`toc.json` 保留原 `level` 与 issue。
7. **后置条目过滤**：`include_toc_backmatter_entries=true`（默认）时保留「序言/前言/致谢/参考文献/附录/索引/后记」条目；关闭时按类别过滤，且必须在 `statistics.filtered_by_config` 记数（15.3 要求报告人工/配置过滤量）。
8. **异常检测**：空标题、重复条目（同标题同页码相邻）、页码非单调（记 `reading_order_reversed`）、页码超出 `N`、页眉页脚误入（与相邻目录页重复的短行）。

置信度：

```
conf_title = 90 基线
  −20 若来自 OCR 且行内平均 OCR 分数 < 70
  −15 若含 U+FFFD 或私用区字符
  −10 若通过续行合并得到
  +5  若原生文本层
conf_level = 95 若正则直接命中；75 若 layout_fallback；50 若 illegal_level_jump
```

### ALG-11 页码观察（8.2）

区域：对每页取 4 个裁剪区（比例可配置）：`header`（顶部 `margin_top_ratio`）、`footer`（底部 `margin_bottom_ratio`），各自再切左/中/右三段（覆盖奇偶页与居中页码）；`page_region=left/right` 的双页扫描在 P0 仅在人工指定或 `two_page_hint` 时启用（8.3、A-16）。

流程（每页，可分批 `pages_scan_batch`）：

1. 若 `text_layer_status in (native, ocr, mixed)`：先用 `extract_text(words)` 在裁剪区取候选，`method=existing_text`（零成本）。
2. 否则渲染 `render_dpi` 灰度图 → OCR（`psm_profiles.page_number`，字符白名单 `0-9ivxlcdmIVXLCDM〇一二三四五六七八九十百千零ABCDEFGH-.·`）。
3. 候选解析（ALG-12 标号解析）；无候选且页面非空白 → 以 `retry_dpi` 重试一次，并扩大区域比例 ×1.5（8.2.2）；仍无 → `unnumbered` 或 `unreadable`（区分依据：区域内是否有任何可见墨迹/文本块）。
4. 过滤规则（8.2.3，命中即丢弃候选并记规则 ID）：
   - 4 位数且落在 1400–2100 且同区域含「年/年份/©/Copyright」→ 年份。
   - 位于页面正文区域（不在裁剪区）→ 不采集。
   - 形如 `(3-2)`、`式(3.2)`、`Fig.`、`Table` 邻近 → 公式/图表号。
   - 与章节号模式一致且位于页顶且同页存在另一底部数字 → 章节号（保留另一个）。
   - 与相邻 3 页序列不一致且不在段边界 → 降分 30 并记 `sequence_outlier`。
   - 水印/扫描机构文字词表命中 → 丢弃。
5. 序列一致性打分：`confidence = base(OCR/文本分数) + 20 若与前后页构成连续序列 − 25 若孤立值 − 15 若同页多个互斥候选（并置 `ambiguous`）`，裁剪到 [0,100]。
6. 每页必须落一条 `PageObservation`（含 `not_scanned` 状态用于 `sampled` 模式），保证 6.5 的全覆盖断言。

### ALG-12 印刷标号解析与规范化（8.2.4）

```python
ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
CHINESE_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
                  "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000}
UNICODE_ROMAN = {"Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V", "Ⅵ": "VI",
                 "Ⅶ": "VII", "Ⅷ": "VIII", "Ⅸ": "IX", "Ⅹ": "X", "Ⅺ": "XI", "Ⅻ": "XII"}

def parse_label(raw: str) -> LabelCandidate | None:
    s = unicodedata.normalize("NFKC", raw).strip(" .·—-")
    s = "".join(UNICODE_ROMAN.get(c, c) for c in s)      # Unicode 罗马数字先归一
    if re.fullmatch(r"\d{1,4}", s):            return arabic(int(s))
    if re.fullmatch(r"[ivxlcdm]{1,8}", s):     return roman_lower(roman_to_int(s))
    if re.fullmatch(r"[IVXLCDM]{1,8}", s):     return roman_upper(roman_to_int(s))
    if s and all(c in CHINESE_DIGITS or c in CHINESE_UNITS for c in s):
        return chinese_num(chinese_to_int(s))
    m = re.fullmatch(r"([A-Z]{1,2}|附录[一二三四五六七八九十]?)[\-–—]?(\d{1,3})", s)
    if m:                                      return prefixed(prefix=m[1], value=int(m[2]))
    return None
```

规则：`iv` 与 `Ⅳ` 规范为同一 `(roman, 4)`；但 `(roman,4)` 与 `(arabic,4)` 永不等价（8.2.4、A-12）。`prefixed`（`A-3`）保留完整标号，P0 不自动拆出末尾数字用于 offset 计算，只允许人工映射（8.3）。歧义大小写罗马（如 `I` vs `1`）：结合同域内其他观察的 style 众数决定，无法决定则 `ambiguous`。

### ALG-13 编号域与分段构建（8.3）

输入：全书 `PageObservation`（`observed` 子集）、手动段、手动锚点。

```
1. 域划分：
   groups = 按 (label_style, prefix) 分组的 observed 序列（按 pdf_page 升序）
   在每组内，检测「值重启」（value 下降到 <= 2 且随后单调上升 >= 3 页）→ 切分新域
   域命名：frontmatter(罗马/位于首个 arabic 域之前) / main(最大 arabic 域) /
           appendix_<prefix> / part_<k> / insert_<k>（无标号连续区间）
   手动 numbering_domain 覆盖自动结果（8.5）

2. 段构建（每域内）：
   d(p) = pdf_page - label_value        # 单页扫描假设
   扫描升序观察，按 d 值相等聚为候选段；容忍单点噪声（孤立不同 d 且被两侧同 d 夹住 → 标记
   sequence_outlier，不切段，但降低该点权重）
   段确认条件：anchor_count >= min_segment_anchors(3) 且锚点覆盖 段首/中/尾 三区中至少两区
   段间空隙：若两段 d 不同，检查空隙内是否存在 unnumbered 页（插页）→ anomalies +=
             unnumbered_insert；若 label 序列跳号 → anomalies += missing_printed_page:<v>
   未达锚点数：仅当 allow_two_anchor_segments=true 时建立段，强制 flag low_anchor_count、
             confidence 上限 70，且该段推断目标永不自动写入（ALG-14 需人工确认，CFG-10）

3. 段置信度（校准目标：满足需求 8.3 的“3 个一致锚点且覆盖段首段尾”的正常段应能达到
   mapping_accept=95，避免保守到把正常段全部推入复核；见 ASM-03）：
   conf = 74
        + 5 * min(anchor_count, 5)                 # 3 锚点 +15，5 锚点 +25
        + 8  if 锚点同时覆盖段首与段尾 else 0
        − 20 if 段长 < 5 页 且 anchor_count < 3
        − 25 if 段内存在 ambiguous 观察
        − 30 if 段跨越任何 anomaly 区间（不得跨异常外推，8.3 末段）
   clamp [0, 100]；若 flag low_anchor_count 则 conf = min(conf, 70)
   参考值：3 锚点 + 覆盖首尾 + 无异常 → 74+15+8 = 97 → 条目 mapping = 95（恰达门槛）
           2 锚点（需显式开关）→ ≤70 → 必须人工确认

4. 禁止：全书单一 offset；跨异常线性外推；用两端同 offset 推断中间无异常（8.3 末段）
```

### ALG-14 条目目标解析（8.5、7.5）

对每个 `TocEntry`，按优先级依次尝试，命中即停并记录 `mapping_method`：

| 优先级 | 来源 | 条件与置信度 |
| --- | --- | --- |
| 1 | 人工条目级目标（已确认） | `method=manual`，`mapping=100`，`human_confirmed=true` |
| 2 | 人工逐页/锚点映射 | `method=manual`，`mapping=99` |
| 3 | 已验证的手动段规则 | `method=manual`，需通过一致性验证（范围内、与已有锚点不矛盾）；否则报错列出受影响条目（8.5，不做“最后一条覆盖”） |
| 4 | 直接观察命中（域+style+value 唯一） | `method=direct_ocr/existing_text`，`mapping = 观察 confidence` |
| 5 | 段内推断 | `method=inferred_segment`，`mapping = 段 confidence − 2`；要求目标页在段 `physical_range` 内 |
| 6 | 标题锚点 | 仅当 `printed_page.value is None` 或第 4/5 项失败；在候选窗口（段推断值 ±3 页，或全域）内渲染+OCR 页首区域，与 `entry.title` 做规范化匹配；唯一命中且相似度 ≥0.85 → `method=title_anchor`，`mapping = 70 + 25*相似度余量`，上限 92；多命中或无命中 → 未解决 |
| 7 | 分组标题父节点 | 原本无页码的纯分组父节点，可继承首个已确认子节点目标，`method=derived_from_child`，`mapping = 子节点 mapping − 5`；仅在 `printed_page.raw is None` 时允许（7.5：不得掩盖“有印刷页码但该页缺失”） |

拒绝条件（写 `issues` 并阻断该条目）：

| 情况 | 错误码 |
| --- | --- |
| 域内该标号在 `reverse_index` 中 `targets=[]` 且 anomalies 含 `missing_printed_page` | `target_missing`（不得跳到相邻页，8.3） |
| 多个候选物理页（重复扫描页） | `mapping_ambiguous`（保留 `candidate_targets`，不自动选） |
| 目标 `< 1` 或 `> pdf_page_count` | `target_out_of_range` |
| 域未解决（`domain_candidates` 多于 1 且无法定夺） | `domain_unresolved` |
| 段被标 `low_anchor_count` 且无人工确认 | `mapping_low_confidence` |

### ALG-15 写入计划与门槛（7.5、9.1）

```
writable(entry) = (entry.human_confirmed) or
                  (entry.conf_combined >= entry_accept and
                   entry.conf_mapping  >= mapping_accept and
                   entry.target.pdf_page is not None and
                   not entry.issues_blocking)

必要祖先集合 = 所有 writable 条目的祖先链（祖先若不可写但为纯分组节点，尝试 ALG-14 第 7 项）

完整模式(partial_output=false)：
    if 存在 非 writable 的条目（含未解决/被拒绝）: plan.writable = False
        → 只输出 toc.json(status=needs_review) + page_map.json + review.*，不生成 PDF，退出码 3
部分模式(partial_output=true)：
    写入 writable 条目 + 可合法挂接的祖先；
    无法合法挂接的条目整支丢弃（不编造层级）；
    产物名含 .partial.，artifacts.mode=partial，
    coverage_selected = 写入条目 / 选定目录条目，
    coverage_all      = 写入条目 / 全部识别到的目录条目（含未选中候选集）  # 11.2 两种口径
```

`conf_combined = min(conf_title, conf_level, conf_mapping)`（保守最小值，9.1 允许“经验证的组合值”，本规格选择最小值以避免平均分掩盖）；`human_confirmed` 不改写机器分数，只置标志（9.1）。

### ALG-16 内容保持验证（10.3.5–10.3.7、A-21、15.3）

对临时产物 `dst_tmp` 与源 `src` 执行，任一项失败 → `ERR_VERIFICATION_FAILED`，不发布：

| 检查 | 方法 | 阈值 |
| --- | --- | --- |
| V1 可重开 | 独立进程重新打开 `dst_tmp` | 必须成功 |
| V2 页数 | `dst.page_count == src.page_count` | 相等 |
| V3 页面几何 | 每页 MediaBox/CropBox/Rotate 完全一致 | 全等（浮点容差 1e-6 pt） |
| V4 书签结构 | 读回 outline，与计划逐项比较标题、层级、目标页、顺序 | 全等 |
| V5 目标合法 | 每个目标 `1 <= page <= N`；目标类型为内部页面跳转（禁止 URI/Launch/JS） | 全等 |
| V6 空标题/非法层级 | 无空标题；首层为 1；层级不跨级 | 无违规 |
| V7 嵌入图像 | 逐页比较 `embedded_image_digests`（stream sha256 集合） | 集合相等；不得出现新 filter 或尺寸变化 |
| V8 文本层 | 抽样页 `extract_text("plain")` 规范化后比较 | 相等（允许尾部空白差异） |
| V9 注释/链接/附件 | 数量与关键属性（类型、矩形、目标）比较；新增仅允许 outline 对象 | 相等 |
| V10 渲染比对 | 对「所有目录目标页 + 分布式抽样 `sample_pages` 页」以同引擎同参数（`verification.render_dpi`，灰度）渲染，逐像素比较 | `max_abs_diff == 0`；退化允许 `mean_abs_diff <= 0.5/255 且 diff_pixels_ratio <= 1e-5`，且必须记录在报告中 |
| V11 加密策略 | 源加密时产物加密属性一致（算法、权限位） | 一致，否则拒绝生成（10.3.4） |
| V12 源不变 | 重算 `src` 全量 sha256，与 `source_hash` 比较 | 相等，否则产物不得标成功（10.3.7） |
| V13 元数据 | Info 字典与 XMP 保持（允许 `ModDate`/`Producer` 变化，且必须在报告列出） | 其余字段相等 |

`verification.mode=all` 时 V10 覆盖全部页面（用于 15.3 视觉保持指标）。所有检查结果写入 `artifacts.verification_json`，含每项 `pass/fail/skipped` 与度量值。

### ALG-17 产物发布（10.3.8、A-20）

```
tmp = output_dir / (".tmp-" + uuid4().hex + ".pdf")        # 同一文件系统
write → fsync(file) → ALG-16 verify → fsync(dir)
target = 命名规则(6.2) 下的首个不存在的名字：
    <safe_stem>.<id_short>.bookmarked.pdf
    若存在：按 existing_output_policy
        reuse_verified_else_new_name:
            若已存在产物的 (source_hash, config_hash) 与本次相同且 verification 通过 → 复用，不重写
            否则 → <...>.bookmarked.<n>.pdf （n 从 2 递增）
        error: ERR_OUTPUT_CONFLICT
提交：os.link(tmp, target)（失败回退 os.replace 到不存在的 target）→ os.unlink(tmp)
     绝不使用 shutil.move 覆盖已存在目标；绝不写入 src 所在目录以外的判断省略（仍受 CFG-02 约束）
落库：单事务写 artifacts + bookmark_states(ai_generated_toc=1)   # 仅此处置位
中断恢复：若 target 存在但 artifacts 无记录 → 用 manifest.json + 文件 sha256 对账，
         验证通过则补写数据库，不重新生成（10.3.9）
```

### ALG-18 缓存键（10.4、M-08）

```
render_key = sha256(f"RENDER/1|{resource_id}|{pdf_page}|{region}|{dpi}|{gray}|{clip}")
ocr_key    = sha256(f"OCR/1|{render_key}|{engine}|{engine_version}|{langs}|{psm_profile}|{preprocess_ops}")
vision_key = sha256(f"VIS/1|{render_key}|{provider}|{model}|{task}|{prompt_version}|{schema_version}")
http_key   = sha256(f"HTTP/1|{provider}|{canonical_query}")     # 不含密钥
```

失效矩阵：

| 变化 | 失效范围 |
| --- | --- |
| 源内容（`source_hash`） | 该资源全部识别缓存、目录分析、映射；书签映射不得被新内容继承 |
| `ocr.engine/langs/dpi/preprocess` | `ocr_*`（`render_*` 仅在 dpi/clip 变化时失效） |
| `vision.model/prompt_version/schema` | `vision_*` |
| `network.cache_ttl_days` 到期 | `http_*`（仅刷新 `bib_enrich`） |
| `output_style` | 仅 `plan/apply` |
| `IDSPEC_VERSION` | 全部资源 ID 需重算（升级需迁移脚本 + 映射表，不得静默改 ID） |

清理策略：LRU + `cache_limit_gb`；`kind in (evidence, human)` 与待复核资源关联的缓存不参与清理（10.4）。

### ALG-19 质量三维评估（6.6）

三个维度独立评估、独立存储（`quality_assessments`），不合并为单一质量分；`quality` 展示字段由三者渲染（2.3）。

**清晰度 clarity**

```
inputs: 页图像素尺寸集合(scan_pdf/图片书册)、页面物理尺寸(pt, 若可得)、
        模糊/倾斜信号、OCR 质量（若已执行）
dpi_estimate =
    None                                        # 硬约束：无可信物理尺寸 → null，禁止编造 DPI（6.6）
    if 页面物理尺寸缺失 或 物理尺寸来自默认值/推测
    else median(px_short_edge / (pt_short_edge / 72))
score = 50
      + 25 * clamp((median_short_edge_px - 1000) / 1500, 0, 1)      # 像素尺寸
      + 15 * (1 - clamp(blur_ratio / 0.2, 0, 1))                    # 模糊页占比
      + 10 * (1 - clamp(mean_skew_deg / 3.0, 0, 1))                 # 倾斜
      + 10 * clamp((ocr_mean_conf - 60) / 30, 0, 1)   if OCR 已执行 else 0
verdict: ok(>=75) / risk(50–74) / confirmed_bad(<50) / unknown(无可用信号)
flags:  low_resolution(risk 及以下)、blurry、skewed；signals 中记录
        {median_short_edge_px, dpi_estimate(可为 null), blur_ratio, mean_skew_deg,
         physical_size_source}
硬约束：clarity 结论不得用于推断 completeness（6.6、默认决策表）
```

**页面完整性 completeness**

```
证据来源（仅以下三类可升级结论，6.6）：
  E1 印刷页码序列断裂（同一编号域内 label 跳号且空隙中无 unnumbered 插页）
  E2 目录条目目标明确缺失（reverse_index 中 targets=[] 且 anomalies 含 missing_printed_page）
  E3 用户提供的证据（review_event / 手动标记）
status:
  unknown               默认；未做全书页码观察，或观察覆盖率 < 90%
  suspected_incomplete  自动过程发现 E1/E2（自动过程通常只能到此为止）
  confirmed_incomplete  E3 人工确认，或 E1+E2 同时指向同一缺页且已渲染两侧页面复核
  confirmed_complete    仅在（全书观察覆盖 100% 且无断裂）且（与权威声明页数一致或人工确认）时
禁止：以图片文件名缺号、分辨率、文件大小作为缺页结论（只能进 quality_flags 作风险信号）
禁止：把空白页、未编号彩页、插图判为缺页
```

**页面顺序 page_order**

```
signals: non_monotonic_runs（同域内 label 相对 pdf_page 逆序的连续段数）、
         duplicate_label_pages（同一 (域,style,label) 对应多个物理页）、
         manifest_order_conflicts（图片书册排序冲突，ALG-04）
score = 100 − 20*non_monotonic_runs − 10*duplicate_label_pages − 10*manifest_order_conflicts
verdict: ok(>=90) / risk(60–89) / confirmed_bad(<60) / unknown(未做观察)
行为：不按页码对 PDF 重排、不删除重复页，仅标记并复核（8.3）
```

自动标签由三维结论派生：`low_resolution`（clarity ≤ risk）、`needs_review`（任一 confirmed_bad 或 suspected_incomplete）、`page_order_anomaly`；用户标签独立存储不受重算影响（6.6）。

## 9. 置信度、复核与人工修订实现

### 9.1 置信度存储结构

不存在“全局唯一置信度”。实现为命名分数集合，每项独立持久化并可解释（需求 9.1）：

| 分数键 | 存储位置 | 生产者 |
| --- | --- | --- |
| `classification` | `resources.classification_confidence` | ALG-06 |
| `field.<name>` | `field_provenance.confidence` | ALG-07/ALG-08、OCR、模型 |
| `ocr_raw.<page>.<region>` | `recognition_cache` 结果内 | OCR 引擎原始分数（不与其他分数比较） |
| `model_self.<task>` | 模型响应内 | 模型自报（仅作信号） |
| `match` | `resources.match_confidence`、`metadata_candidates.match_score` | ALG-08 |
| `toc_page.<page>` | `toc_analyses.toc_candidates_json` | ALG-09 |
| `entry.title/level/mapping/combined` | `toc_entries.conf_*` | ALG-10/ALG-14/ALG-15 |
| `observation.<page>` | `page_observations.confidence` | ALG-11 |
| `segment.<id>` | `mapping_segments.confidence` | ALG-13 |

每个分数必须附带 `explanation: list[str]`（触发的规则 ID + 简述）与 `scoring_version`。`scoring_version` 由代码常量提供，改动评分公式必须递增并在 `schema_meta` 记录，历史记录保留旧版本分数不重算（可比性）。

“来源多不等于可信”：ALG-08 中同一 `payload` 指纹（标题+作者+出版社+年 规范化摘要）在不同 provider 出现时，只按 1 个独立来源计权，并记 `duplicate_upstream` 提示（需求 9.1 末段）。

### 9.2 门槛集中管理

```python
# core/confidence/thresholds.py
@dataclass(frozen=True)
class Thresholds:
    metadata_auto_accept: float = 90
    metadata_review_min: float = 60
    candidate_gap_min: float = 10
    toc_page_accept: float = 90
    entry_accept: float = 90
    mapping_accept: float = 95
    title_anchor_similarity: float = 0.85
    bundle_review_below: float = 70
```

代码中禁止出现字面阈值；所有判定通过 `Thresholds` 注入，便于 15.1 的阈值调优样本与验收样本分离（调优只改配置，不改代码）。

### 9.3 复核项生成规则

`core/review/collect.py` 遍历资源与分析结果，产出 `ReviewItem`，`severity` 判定：

| severity | 触发 |
| --- | --- |
| `blocking` | 阻断自动写入或阻断字段采纳：`target_missing`、`mapping_ambiguous`、`target_out_of_range`、`domain_unresolved`、`metadata_conflict`（关键字段 isbn/title/publisher）、`existing_toc_broken`、`bundle_nesting_ambiguous`、`format_mismatch`、`source_changed` |
| `warning` | 不阻断但需注意：`low_anchor_count`、`sequence_outlier`、`level_inferred`、`illegal_level_jump`、`clarity_risk`、`suspected_incomplete`、`duplicate_image_content`、`title_only` 匹配 |
| `info` | 记录性：`no_identifier`、`network_not_attempted`、`brief_toc_available`、`filtered_by_config` |

排序键 `(severity 序数, resource_id, problem_code, item_id)`；`--pending-only` 仅导出 `review_status=pending` 的对象（9.2）。

`review.md` 渲染契约（模板 `infra/report/review.md.j2`，使用标准库 `string.Template` 或轻量自实现，不引入 Jinja 依赖除非已在锁定清单）：每项包含标题行（severity + 问题码 + 资源短名）、原因、建议动作、当前值/候选值表格、证据图片相对路径、以及可直接粘贴进 `review.json` 的 `decision` 片段。

### 9.4 修订导入算法（9.3、A-19）

```
1. 解析并按 review.schema.json 校验；未知键报错；禁止 YAML/JSON 中的任何代码求值（ARCH-09）。
2. 对每个 item：
   a. 定位记录：resource_id（+entry_id/pdf_page/field）；找不到 → ERR_REVIEW_TARGET_NOT_FOUND
   b. 版本校验：item.source_hash == 当前资源 source_hash，
      且 item.record_version == 当前 record_version
      不一致 → ERR_REVIEW_VERSION_CONFLICT（保留复核记录供重新关联，不套用）
   c. 语义校验：
      - 类型与枚举合法；
      - 父子关系：不得成环（并查集/DFS 检测）、父必须存在、level 与父一致（父 level+1）；
      - 目标页 1..N 且页面存在；position 在可见页面矩形内（11.3）；
      - 编号域必须已声明或同批次新增；
      - manual_segments 自洽（CFG-11）并与已有高可信锚点无矛盾；矛盾则报错列出受影响条目（8.5）
   d. 语义区分：键缺省=不修改；显式 null=清空为“未知”（9.3.2）
3. 写入（单事务）：
   - 更新目标记录，record_version += 1
   - field_provenance.locked_by_human = 1（对被修改字段）；toc_entries.human_confirmed = 1
   - review_events 记录 before/after/operator/note/source_hash/record_version_before
4. 影响面重算（9.3.6）：
   - 仅标题样式变化 → 仅 plan/apply 失效，不重跑 OCR
   - 目标/锚点/段/域变化 → mapping 与其后阶段失效并重新验证受影响目标
   - 源文件变化 → 该资源全部识别缓存失效
5. 撤销：`review import --undo-event <id>` 或 `--restore-version <n>`，写入反向 review_event（不物理删除历史）
6. 输出：逐项 applied/rejected(原因)，退出码 0（全部成功）/3（部分被拒）/2（文件级校验失败）
```

元数据修订写库；书签修订写入新的 `analysis_version`（不覆盖历史分析），随后 `apply` 使用最新版本。两者都不回写源文件（9.3.7、G-01）。

## 10. 状态机、错误码、日志与进度

### 10.1 书签状态机（需求 10.5，ST-BM）

```
not_attempted ──precheck不适用──▶ skipped
      │                     └──precheck错误──▶ failed
      └──适用──▶ analyzing ──证据不足──▶ needs_review ──修订+校验通过──▶ ready
                     │                        └──重新分析──▶ analyzing
                     ├──充分──▶ ready
                     └──取消/信号──▶ interrupted
ready ──获取源锁+输出锁──▶ writing
writing ──产物验证+DB提交成功──▶ completed | partial(显式)
        └──验证失败/IO失败/中断──▶ failed | interrupted
failed/interrupted ──resume──▶ 按检查点回到 analyzing/ready/writing 的最早必要阶段
```

实现为 `core/policy/state_machine.py` 中的显式转换表 `ALLOWED: dict[(from, to), Guard]`；非法转换抛 `IllegalTransition`（编程错误，测试必须覆盖全部合法与若干非法转换）。`completed` 的守卫函数强制检查：`artifact.verified == True and artifact.availability == 'available' and db_committed == True`（10.3.9）。

资源总体状态 `processing_status ∈ {discovered, extracted, enriched, completed, completed_with_review, failed, missing}`，与各阶段状态并存，不得互相替代（10.5）。

### 10.2 错误码表（`core/errors.py`）

`ErrorCode` 为枚举，字段：`code`、`category`、`recoverable`、`blocks_resource`、`blocks_batch`（恒为 `False`，除 `CONFIG_*`/`STORAGE_*`）、`exit_class`。

| 错误码 | 类别 | 可恢复 | 行为 | 需求 |
| --- | --- | --- | --- | --- |
| `permission_denied` | io | 是 | 路径级错误，继续；不建资源 | 14 |
| `unreadable_source` | io | 是 | 同上 | 14 |
| `parse_error` | parse | 部分 | 保留主记录（可 hash 时），字段 null | 14 |
| `corrupt_image` | parse | 部分 | 书册标 `bundle_incomplete`；合并 PDF 阻断 | 14、13.4 |
| `encrypted` / `password_required` | access | 是 | 受控输入密码或跳过；密码不入日志/配置快照 | 14 |
| `unsupported_format` / `format_mismatch` | classify | 否 | 明确不支持或类型复核，不再试其他解析器 | D-05 |
| `ocr_unavailable` / `ocr_failed` / `language_data_missing` | ocr | 是 | 保留已有元数据，阶段降级 | 14 |
| `provider_unconfigured` / `auth_failed` / `rate_limited` / `network_timeout` / `provider_schema_changed` | network | 是 | 网络阶段独立失败；`match_status=unavailable`，禁止记为“查无此书” | 6.5、14 |
| `metadata_not_found` | match | — | `match_status=not_found` | 14 |
| `metadata_ambiguous` / `metadata_conflict` | match | — | 保留本地值 + 复核 | 14 |
| `identifier_unresolved` / `no_identifier` | metadata | — | 语义严格区分（ALG-07） | 6.4.8 |
| `toc_not_found` / `search_incomplete` | toc | 是（后者） | 不生成 PDF，输出搜索范围与结束原因 | 7.3 |
| `existing_toc` / `existing_toc_broken` | toc | — | 跳过 / 单独复核，P0 不重建 | 7.1 |
| `unsupported_native_pdf` | toc | — | 跳过并记录 | 7.1 |
| `mapping_ambiguous` / `target_missing` / `target_out_of_range` / `domain_unresolved` / `mapping_low_confidence` | mapping | — | 阻断条目；完整模式阻断整本 | 8.x |
| `source_changed` / `review_version_conflict` | consistency | 是 | 拒绝过期数据 | D-07、9.3 |
| `disk_full` / `output_conflict` / `database_locked` | storage | 是 | 保留检查点，有限重试；不覆盖已有成品 | 10.3、14 |
| `verification_failed` | verify | 否 | 不发布、不置成功标志，保留诊断 | 10.3、14 |
| `budget_exceeded` / `interrupted` | control | 是 | 保存可恢复进度，二者区分 | 14 |
| `preserve_unsupported` | verify | 否 | 拒绝生成（不产生解密/降级副本） | 10.3.2/10.3.4 |
| `pagemap_incomplete` | internal | 否 | 阻止导出（6.5 断言失败） | 8.1 |
| `config_*` | config | 否 | 批次终止，退出码 2 | 11.1 |

### 10.3 日志与事件

`run.log`（人类可读，行格式）：

```
2026-09-09T00:02:25+08:00 INFO  run=run-…7a1b stage=discover  res=-           发现 1042 个候选对象（跳过 18）
2026-09-09T00:03:10+08:00 WARN  run=run-…7a1b stage=ocr_meta  res=file:sha256:a1b2…  code=ocr_failed 页 4 识别失败（超时 60s），保留已有字段；可恢复
```

规则：

- 每条含 `run_id / stage / resource_id(短) / code / 可读原因 / 可恢复性`；`ERROR` 级附异常堆栈（堆栈只入 `run.log` 与 `events.jsonl.detail.traceback`）。
- 密钥过滤器：`logging.Filter` 对 `Authorization`、`api_key`、`token`、`password` 键与已知环境变量值做 `***` 替换；过滤器在 handler 之前注册，测试 T-SEC-02 断言泄漏为 0。
- `events.jsonl` 顺序写、行原子（单次 `write` + `flush`），`seq` 单调递增，供中断后对账。

### 10.4 进度

`ProgressSink` 每 500 ms 刷新一行（非 TTY 时每 30 s 打印一行 INFO）：

```
[00:12:31] 资源 412/1007  阶段 ocr_meta  页 8,421  OCR 8,421  模型 0/0  待复核 40  错误 5
```

不显示 ETA，除非同类阶段已完成 ≥50 个样本且方差满足 `stddev/mean < 0.5`，此时显示区间估计（`~12–18 分钟`），并标注为估计（13.2）。

### 10.5 退出码

| 码 | 条件（需求 12.1） |
| --- | --- |
| 0 | 请求范围内全部完成，或按既定规则正常跳过 |
| 2 | 配置/参数错误（含 `CFG-*`、Schema 校验失败、依赖自检致命缺失） |
| 3 | 存在待复核项或显式部分结果 |
| 4 | 存在任务失败（资源级 failed） |
| 130 | 用户中断 |

聚合优先级 `4 > 3 > 0`；批量运行同时输出逐项状态（`summary.json.per_resource[]`）。

## 11. PDF 读写适配细则与坐标约定

### 11.1 页码基数（ARCH-06、R2）

| 位置 | 基数 | 转换点 |
| --- | --- | --- |
| 领域模型、JSON、CLI、报告、日志、数据库 | 1-based | — |
| PyMuPDF `Document[i]`、`load_page(i)`、`get_toc(simple=False)[i][3]["page"]` | 0-based | 适配器内 `_to_lib(p) = p - 1` |
| PyMuPDF `get_toc()` 第 3 元素（主页码） | 1-based | 适配器内直接使用，但仍统一经 `_from_lib_toc()` 显式标注 |
| PyMuPDF `set_toc()` 输入项 `[lvl, title, page]` | 1-based | 适配器内 `_to_toc(p) = p`；若同时提供 `dest` 字典，其 `page` 必须为 0-based |

实现要求：适配器中禁止裸算术，必须调用 `PageBase.to_lib/from_lib` 包装函数；单测 T-PDF-01 对首页、末页、越界值断言两套语义（防止 R2 提到的混用）。

### 11.2 打开与只读保障

```python
doc = fitz.open(path)                 # 只读用途
needs_pass_at_open = bool(doc.needs_pass)   # ⚠️ 只能在认证前读取一次，见下
if needs_pass_at_open and password:
    if not doc.authenticate(password): raise Encrypted(...)
assert not doc.is_closed
# 严禁：doc.save(path, incremental=True) / doc.saveIncr() / 任何以 path 为目标的写
```

**必须遵守的库陷阱（实测，PyMuPDF 1.24.14 / MuPDF 1.24.11）**：`Document.needs_pass`
对应 MuPDF 的 `pdf_needs_password()`，其实现是「用**空口令**调用
`pdf_authenticate_password()`」。因此在 `authenticate(pw)` 成功之后再读取 `needs_pass`，
会重置文档的解密状态：文档仍可打开、页数与元数据仍可读，但内容流解压失败
（`MuPDF error: zlib error`），每页 `text_chars` 归零，于是加密的原生书被静默误判为
空白页 → `unknown_pdf`。规格要求：

1. `needs_pass` 与 `is_encrypted` 只在 `open()` 中、认证之前各读一次并缓存；
2. `PdfHandle.needs_password` / `is_encrypted` 只返回缓存值（`is_encrypted` 的语义固定
   为「打开时的加密状态」，因为认证成功后 MuPDF 会把它翻成 `False`）；
3. 回归测试必须同时固定「陷阱确实存在」与「适配器不再触发它」两件事
   （`tests/integration/test_encrypted_store_regression.py`）；
4. 权限禁止提取文本（`permissions & PDF_PERM_COPY == 0`）时，页统计返回
   `readable=False, error=text_extraction_not_permitted`，不得把空文本当成「无文本」。

详见 `docs/decisions/ADR-0001-pymupdf-needs-pass-trap.md`（含被否决的三个方案）。

进程级防护：`infra/paths/guard.py` 提供 `ReadOnlyPathGuard`，在 `apply` 用例内注册被保护路径集合；`PdfWriter` 与文件写入辅助函数在写前断言目标不在保护集合内（ARCH-01 的运行时兜底）。单测 T-SAFE-01 尝试写入源路径必须抛异常。

### 11.3 坐标与位置约定（`toc.json.coordinate_convention`）

- 单位：pt（1/72 in）。
- 原点：**页面可视区域左上角**，x 向右、y 向下。可视区域 = 应用 `/Rotate` 后的 `CropBox`。
- `position = {x, y}` 表示跳转目标点；写入 PDF 时转换为 `/XYZ left top zoom`（PDF 用户空间、原点左下、未旋转），转换公式在适配器内实现并单测：

```
# 记 CropBox = (x0, y0, x1, y1)（PDF 用户空间，原点左下），rotate ∈ {0,90,180,270}
# 可视宽高：rotate in (90,270) → (W, H) = (y1-y0, x1-x0)，否则 (x1-x0, y1-y0)
rotate = 0  : left = x0 + x            ; top = y1 - y
rotate = 90 : left = x0 + y            ; top = y0 + x           # 视图顺时针 90°
rotate = 180: left = x1 - x            ; top = y0 + y
rotate = 270: left = x1 - y            ; top = y1 - x
校验：x0 <= left <= x1 且 y0 <= top <= y1，否则 ERR_TARGET_OUT_OF_RANGE（不越界跳转）
```

- 默认行为：`position = null` → 跳转到目标页顶端（`/XYZ left=x0 top=y1 zoom=0`），符合 7.5 默认。
- 只有当章节标题位置由 OCR/文本层可靠定位（相似度 ≥0.9 且 bbox 完整）时才写 `position`，并在 `evidence_refs` 记 `ev:heading-<page>`。

### 11.4 Outline 写入项

```python
@dataclass(frozen=True)
class OutlineWriteItem:
    level: int          # 1-based，首节点必须为 1，不得跨级
    title: str          # 已按 output_style.title_template 渲染
    pdf_page: int       # 1-based
    position: Position | None
    collapse: bool      # 由 collapse_depth 决定初始折叠
```

标题渲染：`title_template` 支持 `{number}`、`{title}`、`{printed_page}`；`include_printed_page=false` 时模板中的 `{printed_page}` 被移除并规范化空白（连续空白折叠为 1 个，去首尾）。`max_depth` 过滤只作用于输出，`toc.json` 保留完整树并在 `statistics.filtered_by_config.depth_filtered` 记数（11.2：不得靠减少层级掩盖漏识别）。

`PreservePolicy`：`{keep_encryption: bool, keep_annots: True, keep_attachments: True, keep_xmp: True, no_recompress: True}`。PyMuPDF 保存参数固定为 `garbage=0, clean=False, deflate=False, deflate_images=False, deflate_fonts=False, incremental=False, encryption=KEEP(源加密时)`；任一必需项无法满足 → `preserve_unsupported`（拒绝，10.3.4）。

### 11.5 不做的事（7.5 末段）

首版明确不实现：页面内透明链接、可见目录页插入、`Page Labels` 修改、图片重新打包、OCR 文本层写入、页面裁剪/旋转/重排。代码中不存在相关分支，避免误配置触发。

## 12. 并发、事务与锁

### 12.1 并发模型

| 工作类型 | 执行体 | 并行度 | 理由 |
| --- | --- | --- | --- |
| 目录遍历 | 主线程生成器 | 1 | 顺序稳定、可流式 |
| hash / 文件探测 | 线程池 | `runtime.io_workers`（默认 4） | IO 密集，GIL 影响小 |
| PDF/EPUB 解析、渲染、OCR | 进程池 | `runtime.workers`（默认 2） | CPU 密集，隔离崩溃 |
| 网络补全 | 单线程 + 令牌桶 | 1（每 provider） | 严格遵守限流，禁止并发绕过（6.5） |
| 数据库写入 | 单写者线程 | 1 | ARCH-D3 |

进程池使用 `spawn` 启动方式（Windows 兼容），任务参数必须可 pickle（仅传路径与配置摘要，不传句柄）。子进程崩溃（`BrokenProcessPool`）→ 该资源标 `failed(parse_error)`，池重建，批次继续（ARCH-07）。

### 12.2 锁

文件锁实现：目录 `<output>/.locks/`，锁文件 `<sha1(key)>.lock`，内容为 `{pid, host, run_id, key, acquired_at}`；`os.open(O_CREAT|O_EXCL)` 原子创建，跨平台可用；陈旧锁判定：`pid` 不存在或 `acquired_at` 超过 `lock_stale_seconds`（默认 3600）→ 记 `stale_lock_reclaimed` 事件后接管。

| 锁 | key | 作用 |
| --- | --- | --- |
| 资源锁 | `res:<resource_id>` | 同一资源同一任务不得并发（10.1） |
| 输出锁 | `out:<canonical_key(target_path)>` | 输出路径互斥（10.1） |
| 数据库写锁 | SQLite 自身 + 单写者线程 | 配合 `busy_timeout` 与最多 5 次退避重试（`database_locked`） |
| 运行锁 | `run:<output_dir>` | 同一输出目录同时只允许一个同工具运行；否则 `ERR_OUTPUT_CONFLICT` 并提示 |

`apply` 必须同时持有资源锁与输出锁才能进入 `writing`（10.5）。

### 12.3 事务边界

| 用例 | 事务 |
| --- | --- |
| `persist`（S11） | 每资源一个事务：`resources + locations + page_manifest + books + contributors + identifiers + field_provenance + tags + quality` |
| `bib_enrich` | 每资源一个事务写 `metadata_candidates`（+ `network_cache` 可独立提交） |
| `commit`（B10） | 一个事务：`artifacts + bookmark_states + toc_analyses.status + resources.updated_at` |
| `review import` | 整文件一个事务；任一项致命失败则整体回滚（部分被拒项不算致命，记录为 rejected） |
| `export` | 只读快照：`BEGIN DEFERRED` + 单次读；写文件用临时文件 + 原子替换 |

一致性快照：导出使用同一只读事务读取全部表，保证 `snapshot_id` 内部一致（10.1）。

## 13. 增量、恢复与资源生命周期

### 13.1 复用判定

```python
def should_run(stage, resource) -> Decision:
    if stage in cfg.runtime.stage_force:          return RUN("forced")
    prev = stage_repo.get_reusable(resource.id, stage,
                                   source_hash=resource.hash,
                                   config_digest=digest(stage))
    if prev is None:                              return RUN("no_prior")
    if prev.state == "done":                      return SKIP("reuse")
    if prev.state in ("failed","interrupted","budget_stopped"):
        return RUN("retry") if cfg.retry_failed else SKIP("prior_failure_kept")
```

`hash_check_mode`：

| 模式 | 行为 |
| --- | --- |
| `fast_then_verify_changed`（默认） | 用 `(size, mtime_ns, file_id)` 判断“未发现变化”；变化则全量重算 |
| `strict` | 每次全量重算（A-02/A-03 严格用例、`apply` 前强制） |
| `fast_only` | 仅快速检查（导出中必须标注 `hash_verified=false`，不得声称已验证内容） |

### 13.2 资源生命周期

| 观察 | 动作 | 禁止 |
| --- | --- | --- |
| 路径消失，根目录可访问 | `location.status=missing`；无可用副本时 `processing_status=missing` | 删除记录 |
| 根目录不可访问/扫描中断 | 该根下位置状态保持不变，记 `root_unavailable` 事件 | 批量标记删除（A-24） |
| 新路径命中已有 hash | 追加位置；旧路径缺失则记 `moved` | 新建资源 |
| 同路径内容变化 | 新 `resource_id` + `path_history(content_changed)`；旧书签映射不继承 | 复用旧分析（10.4） |
| 输出目录内产物被外部删除/修改 | `artifacts.availability = missing/changed`；`ai_generated_toc` 相应下调为 `false` 并记事件 | 继续声称可用（5.4） |
| 派生产物出现在扫描范围内 | 默认排除（`exclude_globs` + `artifacts.output_path` 比对 + PDF 中 `ebkit` 生产者标记） | 作为新藏书收录（4.4、A-24） |

派生识别的三重判据：路径在输出目录内、`output_path` 或 `output_sha256` 命中 `artifacts`、PDF `Info.Producer` 含 `ebkit/<version>`（写入时添加，属允许的元数据变化并在 V13 报告中列出）。用户显式收录派生 PDF 时，作为独立资源建档并写 `derived_from_resource_id`，其 `has_builtin_toc=true`（5.4）。

## 14. 性能与资源治理

| 措施 | 实现 | 需求 |
| --- | --- | --- |
| 流式发现 | 生成器 + 分批提交，不预先物化全库列表 | 13.2 |
| 分块 hash | 8 MiB 块；大文件不整体读入 | 4.4 |
| 按需渲染 | 每次只渲染当前批 `pages_scan_batch` 页，渲染结果落 `BlobCache` 后立即释放；灰度 + 目标 DPI 双重降低内存 | 2.2、13.2 |
| 像素上限 | `ocr.max_pixels_per_page`（默认 25 MP）；超限先按比例缩放到上限（记 `downscaled_for_ocr`，仅影响识别图，不影响成品） | 13.2 |
| 内存预算 | 主进程按 `runtime.memory_limit_mb` 监控进程树 RSS（`psutil` 可选；缺失时用平台 API/`resource`），超 90% → 降并行度到 1；超 100% → 暂停取新任务并记 `budget_exceeded(memory)`，不反复 OOM 重启 | 13.2 |
| 缓存预算 | `cache_limit_gb`，LRU 清理，保护 evidence/human | 10.4 |
| 超时 | 单页 OCR、单本处理、单次网络、单次模型均可配置超时；超时按可恢复错误处理 | 13.2 |
| 调用计量 | 每次 OCR/渲染/网络/模型调用写 `budget_usage`；有 token/计费信息时记录，缺失时只报调用量，不估算费用 | 13.2 |
| 基准报告 | `tests/metrics/bench.py` 分别报告 hash/parse/OCR/network/mapping/write 耗时与硬件、样本特征 | 13.2 |
| 大规模验收 | ≥1000 页 PDF、≥1000 资源批次；断点恢复与内存曲线记录（A-23） | 13.2 |

## 15. 安全与数据保护实现

| 编号 | 措施 |
| --- | --- |
| SEC-01 | YAML 只用 `yaml.safe_load` + 重复键检测；JSON 用 `json.loads`（无自定义 hook）；一律不 `eval/exec/pickle` 外部数据 |
| SEC-02 | EPUB 解包限制：条目数 ≤ 5000、单条目 ≤ 200 MiB、总解压 ≤ 2 GiB、压缩比 ≥ 200:1 拒绝；路径拒绝绝对路径与 `..`；仅解压到临时目录 |
| SEC-03 | XML：`defusedxml` 或等价配置，禁用 DTD、外部实体、参数实体；HTML 解析用容错解析器但不加载外部资源 |
| SEC-04 | 图像：`Image.MAX_IMAGE_PIXELS` 设为配置值；解码前先 `Image.open` 探测尺寸；损坏图片按 `corrupt_image` 处理，不使批次崩溃 |
| SEC-05 | 密钥：仅从环境变量读取；不写入 `config_snapshot_json`、`manifest.json`、日志、报告；`redact()` 单测覆盖 |
| SEC-06 | 网络：仅 HTTPS；证书校验开启；不跟随跨主机重定向到非白名单主机；不上传页图除非 `vision.allow_remote_images=true` 且 provider 为远程；`--offline` 时 HTTP 客户端被替换为 `DisabledHttpClient`（任何调用抛异常），本地回环地址（127.0.0.0/8、::1）允许用于本地模型服务 |
| SEC-07 | 模型/书目返回内容中的 URL、路径、动作只作为字符串数据；写入 PDF 的目标类型白名单仅 `internal_page_target`（V5） |
| SEC-08 | 临时文件：`tempfile.mkdtemp(dir=output/.tmp)`，权限 0o700，进程退出清理；崩溃残留由 `cache clean` 回收 |
| SEC-09 | 密码：通过 `--password-env`/交互式 `getpass` 提供，不接受 `--password` 明文参数（避免进入 shell 历史与进程列表） |
| SEC-10 | 可重复性：记录工具/依赖/引擎/提示词/配置摘要/源 hash；同缓存输入产出确定性 JSON（ARCH-10）；远程模型不保证逐字一致，故以已确认结果优先，不用重试结果覆盖人工确认（13.3） |

## 16. CLI 规格

### 16.1 `ebook_metadata.py`

```
ebook_metadata.py <command> [options]

commands:
  scan            发现并建档（S1–S12）
  resume          从检查点继续
  review export   导出复核清单
  review import   导入人工修订
  export          导出 JSON 快照
  restore         从 JSON 快照恢复/导入
  remap-root      根路径重映射
  config validate 校验配置并输出生效配置
  doctor          依赖自检（Python 包 / OCR 引擎 / 语言包 / 模型 / provider 凭据）
  cache clean     受控缓存清理
  db backup       数据库备份
  db upgrade      结构升级（自动备份、失败可恢复）

global options:
  --config PATH            可重复，按顺序合并
  --book-config PATH       单书配置
  --set KEY=VALUE          命令行覆盖（最高优先级）
  --db PATH  --output DIR
  --offline                关闭书目网络与远程视觉模型
  --dry-run                仅发现预览
  --workers N  --io-workers N
  --log-level LEVEL  --no-progress  --json-logs
  --run-id ID              指定/复用 run
  -h/--help  --version

scan options:
  --root PATH              可重复
  --file PATH              显式单文件（绕过大小/数量启发式）
  --bundle DIR             显式书册目录
  --only-missing           仅处理尚无记录的资源
  --stage-force STAGE      可重复
  --strict-hash            等价 hash_check_mode=strict
  --max-network N          覆盖 network.max_requests_per_run

resume options:
  --run-id ID (必需)  --retry-failed  --refresh-network  --stage STAGE

review export options:
  --output PATH  --format json|md|html|all  --pending-only  --severity blocking|warning|info

review import options:
  --input PATH  --dry-run  --undo-event ID  --restore-version N  --operator NAME
```

### 16.2 `pdf_ai_bookmarks.py`

```
pdf_ai_bookmarks.py <command> [options]

commands:
  analyze   定位目录、解析条目、扫描页码、构建映射（B1–B6），不写 PDF
  apply     依据审核后的 JSON 写入新 PDF 并验证（B7–B10）
  run       analyze + 满足条件才 apply
  batch     从数据库选取适用书籍批量处理
  inspect   输出源 PDF 的现有导航、页面链接、页面几何、文本层状态（不修改）
  config validate / doctor / cache clean

analyze/run options:
  --input PATH               PDF 文件或目录
  --toc-pages "7-10"         显式目录物理页范围（可重复）
  --password-env VAR
  --scan-mode full|sampled
  --output-dir DIR
  --emit-evidence / --no-evidence

apply options:
  --input PATH (必需)
  --review PATH              审核后的 toc.json 或 review.json
  --output PATH              可选；默认按命名规则生成
  --partial                  显式启用部分模式（等价 partial_output=true）
  --allow-style-only-change

batch options:
  --db PATH (必需)  --eligible-only  --limit N  --resource-id ID(可重复)
  --write-back / --no-write-back
```

### 16.3 CLI 行为约束

- `--offline` 强制替换 HTTP 客户端与远程视觉适配器（SEC-06），并在 `summary.claims` 标注。
- `run` 在计划不可写时输出复核材料并返回 3；不得因此返回 0。
- `analyze` 对原生 PDF 返回 0 并记 `unsupported_native_pdf`（正常跳过），`inspect` 仍可用于任何 PDF。
- 所有命令支持 `--json-logs` 将人类日志改为 JSON 行输出，便于外部编排。
- `doctor` 输出分项结果与修复建议（如缺 `chi_sim` 语言包的安装命令），退出码 2 表示存在致命缺失。

## 17. P1 能力的接口预留

| 能力 | P0 必须留下的接口/行为 | 需求 |
| --- | --- | --- |
| 图片目录合成 PDF | `MergeImagesUseCase` + `ImageToPdfWriter` 端口已定义但默认未启用；`page_manifest` 与派生关系模型已具备；损坏图片默认阻断合并 | 13.4 |
| 双页扫描自动定位 | `page_region` 贯穿观察/目标/写入；P0 检测双页风险（页面宽高比 > 1.3 且中缝空白带存在）→ 标 `two_page_risk`、禁用单页 offset、提供人工目标入口 | 8.3、A-16 |
| 复合标号自动解析（`A-1`） | `LabelStyle.prefixed` 已建模并保留完整标号；P0 仅人工映射 | 8.3 |
| 可视化复核界面 | `review.json` 为唯一编辑契约；`review.html` 为静态渲染，后续 GUI 只需读写同一契约 | 9.2 |
| 跨格式聚类 | `books` 层与 `identifiers` 已可表达同书不同资源；预留 `work_groups` 迁移位（不在 P0 建表） | 3.1、4.4 |
| 竖排/RTL | 版式检测标记 `unsupported_layout_risk` 并转人工，不产生错误条目 | 3.1、7.4 |

## 18. 测试规格

### 18.1 测试分层与门槛

| 层 | 范围 | 运行时间目标 | 覆盖门槛 |
| --- | --- | --- | --- |
| 单元（`tests/unit`） | `core/` 全部算法与状态机；适配器的纯逻辑（页码基数、坐标转换、限流计算） | < 60 s | `core/` 行覆盖 ≥ 90%，分支覆盖 ≥ 80%；`core/identity`、`core/mapping`、`core/policy` 行覆盖 100% |
| 集成（`tests/integration`） | 适配器 + 真实文件（合成样本）+ SQLite；OCR 用可替换的假引擎与（可选）真实 Tesseract | < 10 min | 每个端口至少 1 个真实适配器测试 + 1 个假适配器降级测试 |
| 端到端（`tests/e2e`） | 两个 CLI 的完整命令、退出码、产物、库内容 | < 20 min | A-01…A-24 全覆盖 |
| 指标（`tests/metrics`） | 15.3 指标统计与基准 | 手动/夜间 | 生成报告，不作为 PR 门槛 |

CI 分档：PR 跑单元 + 集成（假 OCR）；夜间跑 e2e + 真实 OCR + 指标。所有测试必须可在无网络环境通过（网络用回放）。

### 18.2 替身与回放

| 替身 | 说明 |
| --- | --- |
| `FakeOcrEngine` | 由样本旁的 `<name>.ocr.json` 提供确定性 words/bbox/conf，可注入失败与超时 |
| `FakeVisionModel` | 按 `task` 返回预置结构化结果；可注入 schema 违规、缺 evidence、超时，用于验证拒绝逻辑（M-05/M-06） |
| `ReplayHttpClient` | 读取 `tests/fixtures/http/<provider>/<key>.json`（含状态码、头、体），支持 `rate_limited`、`auth_failed`、`schema_changed`、`timeout` 场景；录制模式需显式环境变量且默认关闭 |
| `FrozenClock` | 固定时间，保证快照可比对 |
| `MemoryEventSink` | 断言事件序列 |
| `FailingFs` | 注入 `ENOSPC`、`EACCES`、`EBUSY`、写中断（写到一半抛异常） |

真实接口测试（`--run-live`，默认跳过）：小规模、单次、必须走缓存与限流；服务不可用时测试跳过而非失败（15.1）。

### 18.3 合成样本生成器（`tests/fixtures/build.py`）

以脚本生成、可版本控制、无版权风险的样本，覆盖需求 15.1 的边界：

| 生成器 | 产出 | 覆盖的验收点 |
| --- | --- | --- |
| `make_scan_pdf(pages, labels, inserts, missing, dup, restart, dpi, lang)` | 用 Pillow 绘制版式（页眉/页脚页码、正文块），转 PDF（整页图像，无文本层） | A-06、A-12、A-13、A-14、A-17 |
| `make_scan_pdf_with_ocr_layer(...)` | 同上 + 不可见文本层 | A-06 |
| `make_native_pdf(with_outline: bool)` | 文本 PDF，可选 Outline / 仅页面链接 | A-06、A-17、7.1 |
| `make_mixed_pdf()` | 部分页为图像、部分为文本 | A-06 |
| `make_toc_pages(style)` | 单列/双列/三列、点引导线、跨页续页、无「目录」标题续页、简目+详目、双语目录、参考文献页、索引页、图表清单 | A-10、A-11 |
| `make_copyright_page(cases)` | CIP 块、多 ISBN（本版/原版/全套/精装）、OCR 混淆字形、跨页 CIP、书尾版权页 | A-07 |
| `make_epub(version, nav_kind, broken_links, fixed_layout)` | EPUB 2 NCX / EPUB 3 nav / page-list / 坏链接 / 固定版式 | A-05 |
| `make_txt(encoding, size, decode_errors)` | UTF-8/UTF-16/GB18030/BOM/坏字节/小于门槛 | 6.2 |
| `make_image_bundle(count, ratio_extras, blanks, corrupt, dup, naming)` | 图片书册：自然排序、缺号、重复、坏图、混合前缀、含独立 PDF、嵌套子书册 | A-01、A-04 |
| `make_two_page_scan()` | 一张 PDF 页含两书页 | A-16 |
| `make_rotated_cropbox_pdf()` | `/Rotate 90/270`、非默认 CropBox | A-16 |
| `make_encrypted_pdf(owner/user)` | 加密与权限受限 | 14、10.3.4 |
| `make_corrupt_pdf()` | 截断/坏 xref | 14 |
| `make_cjk_paths()` | 中文路径、空格、长路径、Windows 保留名 | 13.1、10.2 |
| `make_duplicate_tree()` | 同内容多路径、改名、内容替换、顺序调整 | A-02、A-03 |
| `make_thousand_page_pdf()` | ≥1000 页（低分辨率，体积受控） | A-23 |

每个样本附 `expected.json`：资源边界与页序、书目版本、目录条目与层级、正确物理页、允许的跳转区域、应拒绝的异常（15.1 要求）。验收样本集与阈值调优样本集分目录存放，测试禁止交叉引用（15.1）。

### 18.4 验收用例到测试的映射

| 需求用例 | 测试 ID | 断言要点 |
| --- | --- | --- |
| A-01 | `T-E2E-A01` | 混杂目录发现完整；父子不重复消费；同目录独立 PDF 出现在结果中；`skipped_objects` 有原因 |
| A-02 | `T-E2E-A02` | 多路径同内容 → 1 条 `resources` + N 条 `resource_locations`；重复运行主记录数不变 |
| A-03 | `T-E2E-A03` | 改名后 `resource_id` 不变；内容/页序改变生成新 ID；旧 `toc_analyses` 不被新资源引用 |
| A-04 | `T-INT-A04` | `1/2/10` 顺序；空白页保留；坏图 → `corrupt_image` + 阻断或复核 |
| A-05 | `T-INT-A05` | NCX/nav 均解析；坏链接 → `toc_validity=partial/broken`；`content_document_count` 与 `page_count_local` 分离且后者为 null |
| A-06 | `T-INT-A06` | 分类矩阵：带 OCR 层扫描 → `scan_pdf` + `text_layer_status=ocr`；原生无 Outline → `native_pdf` 且书签阶段 `skipped(unsupported_native_pdf)`；混合 → `mixed_pdf` + 复核 |
| A-07 | `T-UNIT-A07`+`T-INT-A07` | 校验位、混淆候选上限、角色归属、`isbn=null` 的歧义处理、`no_identifier` vs `identifier_unresolved` |
| A-08 | `T-UNIT-A08` | 硬冲突表逐项触发 → `review`；标题相似不覆盖本地 ISBN |
| A-09 | `T-INT-A09` | 断网/限流/无凭据/无结果四态；重试次数上限；本地字段不变；`match_confidence=null` |
| A-10 | `T-INT-A10` | 多列阅读顺序；跨行合并；简目/详目选择与 `candidate_sets` 保留；无重复拼接 |
| A-11 | `T-INT-A11` | 参考文献正文页得分 < 门槛；正式目录中的「参考文献」条目默认保留 |
| A-12 | `T-INT-A12` | `iv`→前置域物理页；`4`→正文域物理页；两者不互换 |
| A-13 | `T-E2E-A13` | 51→66、81→95、80 无目标；`segments` 有 3 段且 offset 14/15/14；不存在全书统一 offset |
| A-14 | `T-INT-A14` | 页码重启建新域；重复扫描页保留 `candidate_targets` 且 `mapping_ambiguous`；乱序保留显式映射并复核 |
| A-15 | `T-INT-A15` | 无页码条目：唯一标题锚点命中才定位；多命中/无命中 → 未解决 |
| A-16 | `T-INT-A16` | 双页/旋转/非默认 CropBox：禁用单页 offset、提示不适用、人工目标有效、坐标不越界 |
| A-17 | `T-E2E-A17` | 无目录/已有书签/预算耗尽三种情况均不产生新 Outline；退出原因与 `status` 精确 |
| A-18 | `T-E2E-A18` | 默认仅复核材料；`--partial` 产物名含 `.partial.`，`coverage_selected/coverage_all` 均记录 |
| A-19 | `T-E2E-A19` | 人工字段重扫不被覆盖（`locked_by_human`）；源变更后旧 `source_hash` 修订被拒 |
| A-20 | `T-E2E-A20` | 同名输出、`ENOSPC`、写中断、DB 提交中断：源 hash 不变、既有成品不变、可恢复、无 `ai_generated_toc=true` |
| A-21 | `T-E2E-A21` | ALG-16 全 13 项通过；书签标题/层级/目标与计划一致 |
| A-22 | `T-E2E-A22` | 导出→恢复后 ID/路径/修订/来源/派生关系一致；重复导入不新增记录；`db upgrade` 前自动备份且失败可回滚 |
| A-23 | `T-E2E-A23` | 千页 PDF 与千资源批次：峰值内存 ≤ 预算 ×1.1；中断后 `resume` 完成；`budget_usage` 与实际调用一致 |
| A-24 | `T-E2E-A24` | 产物目录被自动排除；根目录掉线时该根下资源不被标记删除 |

### 18.5 额外的强制测试项（超出 A 列表但由条款推出）

| 测试 ID | 断言 | 条款 |
| --- | --- | --- |
| `T-SAFE-01` | 任何写入源路径的尝试抛异常；全测试结束后所有样本 hash 不变（全局 fixture 校验） | G-01、15.3 |
| `T-SAFE-02` | `output.overwrite_source: true` → 退出码 2 | 11.2 |
| `T-SEC-01` | EPUB zip 炸弹、路径穿越、XXE 全部被拒且不影响批次 | 13.3 |
| `T-SEC-02` | 日志/报告/快照中不含密钥、密码、Authorization | 13.3 |
| `T-SEC-03` | `--offline` 下任何 HTTP 调用抛异常；本地回环模型仍可用 | 12.1、13.3 |
| `T-PDF-01` | 页码基数双语义（`get_toc` vs `dest["page"]`）转换正确，含首/末/越界 | R2 |
| `T-PDF-02` | 坐标转换在 4 种 `/Rotate` × 非默认 CropBox 下均落在可见矩形内 | 11.3 |
| `T-CFG-01..13` | CFG-01…CFG-13 每条各 1 个失败用例 + 1 个通过用例 | 11.1 |
| `T-DET-01` | 相同缓存输入两次运行，`catalog.json`/`toc.json`/`page_map.json` 除时间戳与 run_id 外逐字节相同 | 13.3 |
| `T-STATE-01` | 状态机全部合法转换可达；非法转换抛异常 | 10.5 |
| `T-PMAP-01` | `page_map.json` 覆盖全书每页，缺页即导出失败 | 8.1 |
| `T-CONF-01` | 缺字段不得归一化为满分；仅标题匹配不得自动采纳 | 9.1 |
| `T-METRIC-01` | 指标脚本在“零自动采纳”样本上把精确率报为“无可计算样本”而非 100% | 15.3 |
| `T-QUAL-01` | 无可信页面物理尺寸时 `dpi_estimate` 为 `null`；分辨率不得使 `completeness_status` 升级 | 6.6 |
| `T-TXT-01` | TXT 的编码/字符数/解码错误数落库并出现在 `catalog.json`；未确定编码为 `null` | 5.2、6.2 |
| `T-SEG-01` | 3 锚点覆盖首尾的正常段 `confidence >= 95`；2 锚点段（需显式开关）`<= 70` 且永不自动写入 | 8.3、9.1 |

### 18.6 指标统计口径（15.3）

`tests/metrics/report.py` 输出 `metrics.json` + Markdown，字段与分母定义固定：

| 指标 | 分子 | 分母 | 附加要求 |
| --- | --- | --- | --- |
| 条目召回率 | 自动识别到且与人工条目匹配的条目数 | 人工目录完整条目数 | 按「清晰标准目录」子集单独统计 |
| 自动接受条目目标正确率 | 目标物理页落在允许区域的自动接受条目数 | 自动接受条目数 | 同时报告正确/错误绝对数量 |
| 层级正确率 | 父子关系与人工一致的条目数 | 人工条目数 | 不统计“层级数字存在” |
| 版本匹配精确率 | 自动采纳且版本归属正确的资源数 | 自动采纳资源数 | 资源级 |
| 自动化覆盖率 | 自动接受条目数 | 清晰、范围内样本的人工条目数 | 另报“整本无需复核完成率” |
| 视觉保持 | V10 全页比对通过页数 | 总页数 | `verification.mode=all` |
| 源文件保护 | hash 不变样本数 | 全部样本 | 必须 100% |
| 复杂/低清扫描 | 上述指标的独立一组 | 复杂样本子集 | 禁止与清晰样本合并（15.3） |
| 过滤量 | `filtered_by_config` + 人工过滤条目/层级数 | — | 必须报告，防止缩小范围刷召回 |

阅读器验证（15.3 末段）：`docs/manual/reader_check.md` 记录至少两款独立阅读器（名称+版本+平台）对中文标题、展开/折叠、页面跳转、坐标目标的人工检查结果表。

## 19. 交付物与开发分期（WBS）

### 19.1 交付物清单（对应需求 16.1）

| 编号 | 交付物 | 完成判据 |
| --- | --- | --- |
| DEL-1 | 两个 CLI 入口 + 共享包 `ebkit` | `pip install -e .` 后两命令可运行；无重复实现（导入图检查：`entrypoints/*` 仅调用 `ebkit.app`） |
| DEL-2 | `pyproject.toml` + `requirements.lock` + 平台说明 + OCR/视觉配置说明 | 干净环境按文档可装成功（Windows/Linux 各一次记录） |
| DEL-3 | `config/default.yaml` + 中/英单书示例 + `config.schema.json` | `config validate` 对三份配置均通过；Schema 拒绝未知键 |
| DEL-4 | 全部 JSON Schema + DDL + 迁移脚本 | 所有导出样例通过 Schema 校验；`db upgrade` 往返测试通过 |
| DEL-5 | 演示输出集 | 含 1 条冲突元数据、1 份复核清单、1 棵目录树、1 份分段映射、1 个成功成品与 1 个被拒案例 |
| DEL-6 | 使用手册 8 篇 | 首次扫描/断点恢复/联网补全/手动指定目录/修正映射/导入修订/备份恢复/根路径迁移 |
| DEL-7 | 验收样本 + 期望结果 + 自动验证 + 基准 + 已知限制 | `pytest tests/acceptance` 全绿；`metrics.json` 生成；`docs/known_limits.md` 列出未覆盖场景 |

### 19.2 分期与任务分解

阶段划分沿用需求 16.2（P0-A/B/C/D、P1），每个任务给出产出与完成判据。

**P0-A 资源与本地建档**

| ID | 任务 | 产出 | 完成判据 |
| --- | --- | --- | --- |
| WBS-A1 | 包骨架、枚举、dataclass、错误码、日志/事件/进度基础设施 | `core/models`、`core/enums`、`core/errors`、`infra/logging` | 单元测试可运行；`Tristate` 与 `Optional` 约定被 mypy 严格模式接受 |
| WBS-A2 | 配置加载、合并、Schema、CFG-01…13 校验、`config validate`/`show-effective` | `infra/config`、`schemas/config.schema.json` | `T-CFG-01..13` 通过 |
| WBS-A3 | 路径规范化、别名判定、遍历、排除、跳过记录（ALG-01/02） | `core/discovery` | A-01 的发现部分、A-24 排除部分通过 |
| WBS-A4 | 书册判定与排序（ALG-03/04）、`page_manifest` | `core/discovery/bundle.py` | A-01、A-04 通过 |
| WBS-A5 | 内容身份与迁移/副本逻辑（ALG-05） | `core/identity`、`infra/hashing` | A-02、A-03 通过 |
| WBS-A6 | SQLite 迁移、仓储、单写者、事务、备份/升级 | `infra/sqlite_repo`、`migrations/0001` | A-22 的升级往返部分通过 |
| WBS-A7 | PDF/EPUB/TXT/图片读取适配器 + 端口 | `adapters/*`、`ports/*` | 各适配器集成测试通过；A-05 通过 |
| WBS-A8 | 形态分类与文本层判定（ALG-06） | `core/classify` | A-06 通过 |
| WBS-A9 | 本地元数据提取与规范化（日期精度、语言、价格、contributors、TXT 探测落库 `txt_probes`） | `core/metadata` | 单元覆盖；`publish_date` 不补全为 1 月 1 日的用例通过；`T-TXT-01` 通过 |
| WBS-A10 | OCR 端口 + Tesseract 适配 + 版权页/CIP 定位与 ISBN/CIP 解析（ALG-07、M-01…M-08） | `adapters/ocr_tesseract`、`core/metadata/isbn.py` | A-07 通过；`doctor` 能分别报告包/引擎/语言包缺失 |
| WBS-A11 | 质量三维与标签（ALG-19、6.6） | `core/quality`、`core/tags` | `T-QUAL-01` 通过；标签代码稳定、auto/user 分离测试通过 |
| WBS-A12 | `catalog.json` 导出/恢复、`summary.json`、`events.jsonl` | `infra/json_export` | A-22 的导出恢复部分、`T-DET-01` 通过 |
| WBS-A13 | `scan`/`resume`/`--dry-run`/`--offline` 编排与退出码 | `app/scan.py`、`entrypoints/ebook_metadata.py` | 离线完整建档 e2e 通过；退出码矩阵测试通过 |

阶段判据（需求 16.2 P0-A）：普通混合书库可离线完整建档，增量与唯一身份正确 → `T-E2E-A01/A02/A03/A04/A05/A06` + `T-SAFE-01` 全绿。

**P0-B 书目补全与复核**

| ID | 任务 | 完成判据 |
| --- | --- | --- |
| WBS-B1 | `HttpClient`（超时/重试/退避/`Retry-After`/限流/缓存） | 回放测试覆盖 4 类网络状态；无并发绕过限流的代码路径 |
| WBS-B2 | `bib_google_books` / `bib_open_library` / `bib_local_table` 适配 | `selfcheck` 区分未配置与鉴权失败；`edition_level` 正确标注 |
| WBS-B3 | 匹配评分与硬冲突（ALG-08）、字段级保守合并 | A-08、A-09、`T-CONF-01` 通过 |
| WBS-B4 | 预算与待补全任务、`--refresh-network` | 预算耗尽 → `budget_stopped` + `claims.network_completed=false` |
| WBS-B5 | 复核项生成、`review.json/md/html`、`review export` | 9.2 内容项齐全；排序与 `--pending-only` 正确 |
| WBS-B6 | 修订导入、冲突检测、撤销/恢复、审计（9.3） | A-19 通过；环检测/越界/过期 hash 用例通过 |

**P0-C 书签核心闭环**

| ID | 任务 | 完成判据 |
| --- | --- | --- |
| WBS-C1 | `precheck` 适用性矩阵、锁、输出规划（7.1） | 7.1 表逐行用例通过；签名 PDF 默认跳过 |
| WBS-C2 | 目录页定位（ALG-09）与候选集合 | A-10、A-11、A-17 部分通过 |
| WBS-C3 | 条目结构化与层级（ALG-10） | A-10 通过；多列/续行/无编号条目用例通过 |
| WBS-C4 | 页码观察（ALG-11/12）与全书覆盖断言 | A-12、`T-PMAP-01` 通过 |
| WBS-C5 | 编号域/分段（ALG-13）与异常检测 | A-13、A-14 通过；禁止全书 offset 的负向测试通过 |
| WBS-C6 | 目标解析（ALG-14）与标题锚点 | A-15 通过 |
| WBS-C7 | 视觉模型端口与至少一个适配实现（结构化输出、预算、回退） | 假模型注入违规输出被拒；纯 OCR 模式可完成闭环 |
| WBS-C8 | `plan`（ALG-15）、`toc.json`/`page_map.json` 导出 | A-18 通过；两种覆盖率口径同时输出 |
| WBS-C9 | `PdfWriter` + Outline 写入 + 坐标（11.3/11.4） | `T-PDF-01/02` 通过 |
| WBS-C10 | `analyze/apply/run` CLI 与两阶段状态机 | `analyze` 不写 PDF；`apply` 校验四项入口条件 |

**P0-D 联动与发布验证**

| ID | 任务 | 完成判据 |
| --- | --- | --- |
| WBS-D1 | 内容保持验证（ALG-16） | A-21 通过；V1…V13 各有独立单测（含故意破坏用例） |
| WBS-D2 | 原子发布与对账恢复（ALG-17） | A-20 通过；`FailingFs` 注入全部生效 |
| WBS-D3 | `batch` + 数据库回写 + 派生关系 | 派生产物不被当新藏书；`ai_generated_toc` 仅在提交后置位 |
| WBS-D4 | 增量/缓存/失效矩阵（ALG-18、第 13 章） | 仅样式变化只重写；仅引擎变化只失效识别缓存的用例通过 |
| WBS-D5 | 性能与预算治理（第 14 章） | A-23 通过；基准报告产出 |
| WBS-D6 | 验收样本集、指标脚本、手册、已知限制 | DEL-5/6/7 完成；15.3 全指标有数值或“无可计算样本”标注 |

**P1**：图片合并 PDF（13.4）、双页自动定位、复合标号自动解析、可视复核界面、跨格式聚类——各自单独确定样本范围与目标，接口已在 P0 预留（第 17 章）。

### 19.3 分期纪律

- 仅完成 P0-A/B 不得声称交付两个工具（需求 16.2 末段）；`--version` 输出中包含 `capabilities` 列表，未完成能力显式标注 `not_implemented`。
- 每阶段结束产出：测试报告、指标（若适用）、已知限制更新、ADR 更新。

### 19.4 实现进度（截至 DEV-SPEC v1.0 修订日 2026-09-09）

以 `ebkit.CAPABILITIES` 为唯一权威声明，`doctor` 与 `--version` 输出同一份数据（19.3）。

| WBS | 状态 | 交付内容 | 验证 |
| --- | --- | --- | --- |
| WBS-A1 | 部分完成 | 枚举、领域模型、错误码、确定性 JSON 输出、事件与日志（`events.jsonl` + `run.log`，含密钥脱敏） | `tests/unit/test_infra.py`、`tests/unit/test_events.py` |
| WBS-A3 | 部分完成 | 路径规范化、别名判定、PDF 发现、排除与跳过记录（ALG-01/02 的 PDF 子集） | `tests/unit/test_infra.py` 的 D-01…D-06 用例 |
| WBS-A5 | 部分完成 | 单文件内容身份 `file:sha256:` + 快速检查三元组（ALG-05 的单文件部分） | `test_identity_is_content_based` |
| WBS-A7 | 部分完成 | `PdfReader/PdfHandle` 端口 + PyMuPDF 适配器（页码基数、坐标、加密、签名、导航、页统计） | `tests/integration/test_classify_pdf.py` |
| WBS-A8 | **完成** | ALG-06 形态与文本层分类（`CLS-P*/D*/T*`） | 38 项单元 + 真实语料交叉校验 |
| WBS-A11 | 部分完成 | 清晰度维度（ALG-19 的像素/DPI 子集）+ 自动标签 | `test_clarity_*`、`test_low_resolution_scan_flagged` |
| WBS-C1 | 部分完成 | 需求 7.1 预检矩阵（适用性判定，尚无锁与输出规划） | `tests/unit/test_eligibility.py` 全表 |
| WBS-B5 | 部分完成 | 分类阶段的复核清单：`review.json` + 可读 `review.md`（三级严重度、原因、建议、证据），排序与编号稳定 | `tests/unit/test_review.py`、`test_review_artifacts_written_when_problems_exist` |
| 其余 | 未开始 | EPUB/TXT/图片书册、OCR、联网、目录解析、映射、书签写入 | — |

尚未实现的部分在 `CAPABILITIES` 中标 `not_implemented`；命令行不提供对应子命令，
避免「有入口无能力」的误导。

真实语料基准（21 本、1.4 GB、4 进程、含全部文件 SHA-256）：总耗时 2.0 s；
分类结论与独立信号（中部页整页图像比例 + 每页字节数）一致率 21/21；
复核项 6 条（阻断 0 / 注意 3 / 记录 3），事件 24 条（INFO 23 / WARN 1）。

产物完整性对照规格 6.1：`classification.json`/`.jsonl` + `summary.json` +
`events.jsonl` + `run.log` 每次必出；`review.json` + `review.md` 仅在存在复核问题时
产出（e2e 用例双向断言：干净语料不得生成 review.*）。

## 20. 追溯矩阵

### 20.1 强制原则

| 需求 | 实现位置 | 验证 |
| --- | --- | --- |
| G-01 不覆盖源文件 | ARCH-01、11.2 `ReadOnlyPathGuard`、ALG-17、CFG-01 | `T-SAFE-01/02`、A-20、A-21、15.3 源保护指标 |
| G-02 保留来源与证据 | ARCH-04、`field_provenance`、`evidence_refs`、6.6 | `T-CONF-01`、A-07、A-08、可追溯性指标 |
| G-03 区分未知/失败/未执行/不存在 | ARCH-03、`Tristate`、`ObservationStatus`、`MatchStatus`、`identifier_unresolved` vs `no_identifier` | A-07、A-09、`T-PMAP-01` |
| G-04 一资源一主记录 | 3.2 主键与唯一索引、ALG-05、单写者事务 | A-02、A-03、A-22 |
| G-05 物理页为最终依据 + 置信度与方法 | ARCH-06、`Target.mapping_method/confidence`、ALG-13/14 | A-12、A-13、A-16 |
| G-06 人工优先 | ARCH-05、`locked_by_human`、`human_confirmed`、ALG-14 优先级 | A-19 |
| G-07 本地优先、双开关 | ARCH-08、1.2、SEC-06、`--offline` | `T-SEC-03`、A-09、离线能力指标 |
| G-08 单本失败不拖垮批次 | ARCH-07、错误码 `blocks_batch=False`、进程池崩溃处理 | A-09、A-20、A-23 |

### 20.2 章节级追溯

| 需求章节 | 实现位置 | 验证 |
| --- | --- | --- |
| 4.1 D-01…D-07 | ALG-01/02、5.2 `input.*`、`skipped_objects`、`path_errors` | A-01、A-24、`T-CFG-*` |
| 4.2 图片书册 | ALG-03、`member_manifest`、`force_accept/exclude` | A-01、A-04 |
| 4.3 图片顺序 | ALG-04、`page_manifest` | A-04 |
| 4.4 身份与副本 | ALG-05、`resources`/`resource_locations`/`path_history` | A-02、A-03、A-22 |
| 5.2/5.3/5.4 字段字典 | 2.2 dataclass、3.2 DDL（含 `txt_probes`）、6.3 `catalog.json` | Schema 校验、A-05、A-22、`T-TXT-01`（编码/字符数持久化与导出） |
| 6.2 本地提取 | 4.1 端口、ALG-06、WBS-A7/A9 | A-05、A-06 |
| 6.3 M-01…M-08 | 4.3 端口、ALG-11、ALG-18 缓存、`vision_output.schema.json` | A-07、WBS-C7 用例 |
| 6.4 ISBN/CIP | ALG-07 | A-07 |
| 6.5 联网检索与合并 | 4.4 端口、ALG-08、WBS-B1…B4 | A-08、A-09 |
| 6.6 标签与质量 | ALG-19、WBS-A11、`tags`/`quality_assessments` | 标签稳定性单测、完整性默认未知用例、`T-QUAL-01`（无物理尺寸时 `dpi_estimate=null`） |
| 7.1 预检 | WBS-C1、10.1 状态机 | 7.1 表逐行用例、A-17 |
| 7.2 两阶段 | 7.3 编排、CLI `analyze/apply/run` | A-18、A-21 |
| 7.3 目录页定位 | ALG-09 | A-10、A-11、A-17 |
| 7.4 条目结构化 | ALG-10 | A-10、A-15 |
| 7.5 写入规则 | ALG-15、11.3、11.4、11.5 | A-18、A-21、`T-PDF-01/02` |
| 8.1 映射结构 | 2.2 `PageObservation/MappingSegment`、6.5 `page_map.json` | `T-PMAP-01` |
| 8.2 页码识别策略 | ALG-11、ALG-12 | A-12、A-14 |
| 8.3 分段与异常 | ALG-13 | A-13、A-14、A-16 |
| 8.4 映射示例 | ALG-13/14 的段构建与缺页处理 | A-13（固定数值断言） |
| 8.5 人工映射优先级 | ALG-14 优先级表、CFG-11、9.4 | A-19、手动段冲突用例 |
| 9.1 置信度 | 9.1/9.2、ALG-15 `min()`、`scoring_version` | `T-CONF-01`、`T-METRIC-01` |
| 9.2 复核材料 | 6.8、9.3 | A-18、review 内容项检查 |
| 9.3 修订导入 | 9.4 | A-19 |
| 10.1 存储与导出 | 第 3 章、6.3、12.3 | A-22、`T-DET-01` |
| 10.2 输出产物 | 6.1、6.2 | 产物清单检查、长路径/中文名用例 |
| 10.3 成品保护与验证 | ALG-16、ALG-17、11.2、11.4 | A-20、A-21 |
| 10.4 增量与缓存 | 第 13 章、ALG-18 | WBS-D4 用例、A-24 |
| 10.5 状态与恢复 | 10.1 状态机、7.4 检查点 | `T-STATE-01`、A-20 |
| 11.1/11.2/11.3 配置 | 第 5 章、CFG-01…13 | `T-CFG-01..13`、`T-SAFE-02` |
| 12.1 命令行 | 第 16 章 | 退出码矩阵、`doctor`/`config validate` 用例 |
| 12.2 交换数据 | 6.4、11.3 坐标约定 | Schema 校验、`T-PDF-02` |
| 13.1 平台依赖 | DEL-2、`doctor` | 双平台安装记录 |
| 13.2 性能 | 第 14 章 | A-23、基准报告 |
| 13.3 数据保护与可重复性 | 第 15 章 | `T-SEC-01/02/03`、`T-DET-01` |
| 13.4 图片合并（P1） | 第 17 章预留 | P1 单独验收 |
| 14 异常与日志 | 10.2、10.3、6.9 | 各错误码用例、`summary.claims` 检查 |
| 15 验收 | 第 18 章 | `pytest tests/acceptance` + `metrics.json` |
| 16 交付与分期 | 第 19 章 | 阶段判据 |
| 17 外部依据 R1–R5 | R1→`EpubReader`（nav/page-list/reflowable）；R2→11.1；R3→`bib_google_books`；R4→`bib_open_library` 限频与缓存；R5→ALG-07 `isbn10_to_13` 单向 | A-05、`T-PDF-01`、回放测试、ISBN 转换单测 |

## 21. 假设、开放问题与已知限制

### 21.1 本规格新增的实现假设（可调整，不改变需求）

| 编号 | 假设 | 影响 | 复核方式 |
| --- | --- | --- | --- |
| ASM-01 | 目录页评分权重与排除词表（ALG-09）初值有效 | 目录定位召回/误判 | 用调优样本集校准，写入 `docs/tuning_log.md` |
| ASM-02 | 页码裁剪区比例 0.15 覆盖多数中文印刷书 | 页码观察召回 | 同上；对失败样本改用 `retry_dpi` + 区域 ×1.5 |
| ASM-03 | `conf_combined = min(...)` 的保守策略不会过度拒绝；ALG-13 段置信度公式已校准为「3 个一致锚点 + 覆盖段首尾 + 无异常 → 97」，使正常段条目 `mapping = 95` 恰达门槛 | 自动化覆盖率 | 指标报告中同时给出「若改用加权组合」与「若 mapping_accept=93」的对比数字，供需求方决策 |
| ASM-04 | 简繁折叠采用内置映射表（非 OpenCC 依赖） | 标题匹配相似度 | 若召回不足，评估引入 OpenCC 作为可选依赖 |
| ASM-05 | 渲染比对以同引擎同参数逐像素相等为准；PDF 结构变化不影响像素 | 视觉保持判定 | ALG-16 V10 的退化容差必须在报告中出现次数为 0，否则升级为缺陷 |
| ASM-06 | 陈旧锁超时 3600 s 合理 | 并发恢复 | 长任务（千页）实测后调整 |

### 21.2 开放问题（需需求方或接入前确认）

| 编号 | 问题 | 现状处理 |
| --- | --- | --- |
| OQ-01 | 中文 CIP / 图书馆 / 读秀类接口的访问条件与授权 | 保留 `bib_duxiu` 占位适配器，默认不可启用；不虚构端点（需求 17） |
| OQ-02 | 是否允许启用 `pikepdf` 备用写入后端（ARCH-D4） | 默认关闭；需要 ADR 批准后才纳入锁定依赖 |
| OQ-03 | 加密 PDF 是否允许在无法保持加密策略时输出（当前：拒绝） | 按 10.3.4 拒绝；如需变更须需求方书面确认 |
| OQ-04 | 固定版式 EPUB 的“一页对应什么”验证方法 | 未实现验证前 `page_count_local`/`epub_fixed_pages` 保持 null（5.2） |
| OQ-05 | 指标目标值（≥95%/≥99% 等）的最终统计口径与样本 | 以实际藏书样本固定测试集后确认（15.3 明确为建议目标） |
| OQ-06 | macOS 是否纳入首版支持矩阵 | 代码保持兼容（大小写不敏感文件系统已处理），但不承诺验收（13.1） |

### 21.3 首版明确不做（写入 `docs/known_limits.md`）

全书 OCR 文本层、翻译、正文重排、原生无书签 PDF 自动建目录、MOBI/AZW/DJVU/CBZ/压缩包、自动下载、DRM 解除、页面内透明链接、可见目录页插入、Page Labels 修改、图片重打包、竖排与复杂 RTL 自动版式、多分册自动合并、GUI 编辑器（均见需求 3.1/7.5/16.3）。

---

**规格状态**：已覆盖需求基线第 1–17 章全部条款并给出实现路径、判据与追溯关系。阈值与评分权重为待校准初值；标注为 `P1/P2` 的能力仅保留接口。任何对需求条款的偏离必须先修改需求基线。
