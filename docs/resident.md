# 本机 OCR 常驻推理

在一本书里连续识别多张图片时，GLM-OCR 或 DeepSeek-OCR 2 可以重复使用已经加载的模型，省去每一页启动进程和加载权重的时间。此功能适用于 Linux。RapidOCR 会在整书识别期间复用自己的会话，无需额外设置。

## 启用方法

1. 在项目根目录安装所需模型和运行程序。新安装的 b13800 运行包同时包含 `llama-mtmd-cli` 和 `llama-server`。如果此前已经安装专用 OCR，先运行 `ebkit-ocr status`。结果里的 `server` 为 `false` 时可运行 `ebkit-ocr runtime` 补齐程序，不必重新下载权重。
2. 在工作台打开“模型设置”，选择“智能混合”、GLM-OCR 或 DeepSeek-OCR 2，勾选“内存充足时，在本书内复用专用模型”并保存。
3. 转换一份多页扫描件。在报告的 `ocr_details` 中检查逐页的 `local_path`。`resident` 表示使用了常驻进程，`short` 表示按图片启动独立进程。`local_notice` 会说明回退原因。复用检查点时，`cached` 为真，记录的是最初计算时的路径。

在已经激活的 Python 环境里首次安装 GLM-OCR 可执行以下命令。

```bash
python init.py --models glm-ocr --yes
ebkit-ocr status
ebkit-web
```

若需离线补齐程序，可使用原版压缩包。安装前会校验归档和两个可执行文件的 SHA-256。

```bash
ebkit-ocr runtime --archive ./offline/llama-b13800-bin-ubuntu-x64.tar.gz
```

Docker 用户可以在[部署教程](docker.md)中的同一个数据卷里安装模型。以下两条命令分别用于检查状态和更新运行程序。

```bash
docker compose run --rm web ebkit-ocr status
docker compose run --rm web ebkit-ocr runtime
```

## 系统何时会复用模型

工作台默认关闭常驻。设置 `EBKIT_OCR_RESIDENT=1` 可以改变初始偏好。明确保存过的网页开关优先，后续新任务、继续转换和增量任务会使用保存值。排队中的任务沿用提交时的选择。校订选区和模型测试使用独立的识别会话，单次请求结束就释放进程。

程序在申请本机锁之前和取得锁之后分别检查一次可用内存。以系统可用内存与容器 cgroup 剩余空间中的较小者为准。默认需要两个 GGUF 文件的大小加上 1536 MiB 推理缓冲和 1536 MiB 系统预留。

| 模型 | 两个权重合计 | 默认要求的可用内存 |
| --- | ---: | ---: |
| GLM-OCR | 约 1.34 GiB | 约 4.34 GiB |
| DeepSeek-OCR 2 | 约 2.29 GiB | 约 5.29 GiB |

物理内存总量和当前可用内存有差别。比如一台 8 GiB 主机当时只有 5 GiB 可用，GLM-OCR 有机会常驻，DeepSeek-OCR 2 会逐页加载。内存探测无法保证后续始终有充足空间。短进程在推理期间仍需要足够内存，资源紧张时建议使用 RapidOCR。

## 回退、并发与隐私

- 没有兼容程序、无法确认可用内存、内存不足或常驻进程启动失败时，程序会改用本机短进程。不会自动改用远程 OCR。
- POSIX 系统通过同一运行程序上的文件锁限制大型模型并发。默认最多等待 20 秒。允许回退时，暂时占用或单页推理超时只影响该页，下一页仍尝试所选引擎。关闭回退时会停止并报告页码。
- 常驻服务只监听本机回环地址，使用随机端口和每次启动生成的临时口令。推理请求不经过系统代理。模型以离线参数启动，标准输出和错误日志不写入任务目录。这些措施适用于可信的单用户主机。
- 整书 OCR 阶段结束、空闲超时或进程关闭时释放常驻模型。Linux 启动器还会请求内核在父进程退出时终止推理进程，降低取消后继续占用资源的风险。

## 可选环境变量

| 名称 | 默认值 | 用途 |
| --- | --- | --- |
| `EBKIT_OCR_RESIDENT` | 关闭 | `1`、`true`、`yes`、`on` 表示允许尝试常驻 |
| `EBKIT_LLAMA_SERVER` | 自动检测 | 自行提供可信的兼容程序绝对路径。自定义路径由部署者负责验证 |
| `EBKIT_OCR_LOCK_WAIT` | 20 | 最多等待锁的秒数，`0` 表示不等待 |
| `EBKIT_OCR_TIMEOUT` | 120 | 每张图的推理超时秒数 |
| `EBKIT_OCR_RESIDENT_START_TIMEOUT` | 90 | 常驻服务启动超时秒数 |
| `EBKIT_OCR_RESIDENT_IDLE` | 120 | 空闲多少秒后释放，`0` 表示关闭空闲回收 |
| `EBKIT_OCR_RESIDENT_OVERHEAD_MB` | 1536 | 推理缓冲估算，单位 MiB |
| `EBKIT_OCR_RESIDENT_RESERVE_MB` | 1536 | 系统预留内存，单位 MiB |

## 本机验证

安装开发依赖后可跑模拟测试。第二条命令使用已安装的真实程序和权重，要求满足内存门槛。没有相应资源时跳过真实推理。不要为通过测试而在生产机器上降低内存预留。

```bash
python -m pytest tests/integration/test_resident.py -q
EBKIT_TEST_REAL_RESIDENT=1 python -m pytest tests/integration/test_resident.py::test_real_resident_smoke -q
```

完整的引擎选择、模型来源和识别报告说明见 [OCR 使用指南](ocr-engines.md)。
