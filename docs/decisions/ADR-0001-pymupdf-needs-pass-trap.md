# ADR-0001：PyMuPDF `needs_pass` 会废掉已认证文档的解密密钥

日期：2026-09-09
状态：已接受（已实现并有回归测试固定）
影响范围：`src/ebkit/adapters/pdf_pymupdf/reader.py`、所有加密 PDF 的分类结果

## 现象

对一个 AES-256 加密、口令正确的原生 PDF 执行分类，得到 `book_type=unknown_pdf`、
所有抽样页 `text_chars=0`（判为 `blank`），stderr 出现：

```
MuPDF error: library error: zlib error: invalid distance too far back
MuPDF error: syntax error: syntax error in content stream
```

而直接用 PyMuPDF 打开同一文件、认证后抽取文本完全正常（541 字符）。

## 定位过程

在 `page_shape_stats` 前后插入文本长度探针，逐调用二分，得到确定的翻转点：

```
[right after open]        text=541
[after signature_info]    text=541
[before signature_info]   text=0      ← 中间只发生了一次属性读取
```

翻转点位于读取 `handle.needs_password` 时，该属性当时实现为
`bool(self._doc.needs_pass) and not self._authenticated`。

MuPDF 的 `pdf_needs_password()` 实现是「用**空口令**调用
`pdf_authenticate_password()` 并看是否成功」。对已经用正确口令认证过的文档，
这次空口令认证会**重置文档的解密状态**：文档对象仍可用、页数与元数据仍可读，
但内容流已无法解密，于是解压报 zlib 错误、文本抽取全空。

因此这是「读取一个看似只读的属性产生副作用」的陷阱，且失败是**静默的**：
不抛异常，只是让每一页看起来都是空白页 —— 恰好会被形态分类当成
「无文本、无图像」，从而把加密的原生书误判为 `unknown_pdf`。

## 决策

1. `needs_pass` 与 `is_encrypted` 只在 `PdfReader.open()` 中、**认证之前**读取一次并缓存。
2. `PdfHandle.needs_password` / `is_encrypted` 一律返回缓存值，认证成功后不再触碰
   底层属性。`is_encrypted` 的语义明确为「打开时的加密状态」（认证后 MuPDF 会把
   `is_encrypted` 变成 False，直接透传会让报告失真）。
3. 在 `needs_password` 的 docstring 中写明原因，防止后续重构「优化」掉缓存。
4. 用回归测试固定两件事：
   * `test_mupdf_needs_pass_trap_is_real`：直接用 fitz 复现该陷阱（若上游修复，
     该用例会失败并提示可以简化适配器）；
   * `test_handle_never_touches_needs_pass_after_auth`：读取全部报告字段之后，
     内容仍可抽取。

## 被否决的方案

| 方案 | 否决原因 |
| --- | --- |
| 认证成功后再 `authenticate()` 一次 | 实测使情况更糟：重新派生密钥后已解密对象被二次解密，出现大量 zlib 错误，20/20 次分类全部失败 |
| 认证后调用 `fitz.TOOLS.store_shrink(100)` 清空对象缓存 | 实测无效；且当时的因果假设（全局缓存污染）本身是错的 |
| 加密文档改用内存流打开 | 能规避，但对大文件要整体读入内存，违反 13.2 的内存预算；且未触及根因 |

## 附带修正

同一轮调查还发现：当 PDF 权限禁止提取文本时，`get_text()` 返回空字符串。
若按「无文本」处理会把受限文档误判为空白页，违反 G-03。现在适配器检查
`permissions & PDF_PERM_COPY`，禁止提取时把页记为 `readable=False` +
`error=text_extraction_not_permitted`，书级结论落到 `unknown_pdf` 并打
`restricted_permissions` 标签，由人工复核。
