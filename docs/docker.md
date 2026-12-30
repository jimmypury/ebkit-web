# 使用 Docker 部署 ebkit-web

以下命令在仓库根目录运行。需要 Docker Engine 和 `docker compose` 插件。容器以非特权用户运行，默认只发布到本机 `127.0.0.1:8765`。工作台供可信的单用户使用，没有账号隔离。请勿公开到互联网。

已验证 Linux x86-64。镜像约 1.3 GB，所有附加模型的权重合计约 4.22 GB。还需要给上传副本、检查点、导出和备份留出额外空间。专用 OCR 的预编译运行包适用于 Linux x86-64，其他架构的兼容性需自行确认。

## 1. 首次启动

```bash
docker version
docker compose version
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

状态变为 `healthy` 后打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。第一次可直接用 RapidOCR 和本地版面规则试转一本书。服务启动时不会自行下载附加模型。

如果本机已运行工作台，可给容器指定另一个端口。后续管理同一个实例的命令应沿用这个设置。

```bash
export EBKIT_PORT=9000
docker compose up -d --build
```

此时打开 [http://127.0.0.1:9000/](http://127.0.0.1:9000/)。容器内部仍监听 8765。若使用远程服务器，可通过已授权的 SSH 连接转发回环端口，在自己的浏览器访问相同的本机 URL。

## 2. 构建选项

[Dockerfile](../Dockerfile) 基于 Python 3.12 与 Debian Bookworm，安装 Web 依赖、OpenCV 运行库和 Python 安装包。[构建白名单](../.dockerignore) 仅放行代码、入口和打包所需文件。个人书库、工作台数据、环境文件及权重不进入镜像。容器运行时使用安装好的软件包，无需挂载源码。

默认使用 Debian 官方软件源与 PyPI。网络受限时可显式指定无凭据的公开镜像。不要把访问令牌、用户名或密码写进构建参数，这些信息可能留在构建记录中。

```bash
EBKIT_PUBLIC_DEBIAN=https://mirrors.tuna.tsinghua.edu.cn \
EBKIT_PUBLIC_PYPI=https://pypi.tuna.tsinghua.edu.cn/simple \
docker compose build

docker compose up -d
```

如果已经在同一台主机上完成单独构建，例如镜像名为 `ebkit-web:deploy-local`，可直接使用该镜像。

```bash
export EBKIT_IMAGE=ebkit-web:deploy-local
docker compose up -d --no-build
```

## 3. 安装模型

以下命令会启动一次性容器，与正式服务使用同一个数据卷。推荐先预览，再安装并校验。

```bash
docker compose run --rm web python /app/init.py --list
docker compose run --rm web python /app/init.py --dry-run --recommended
docker compose run --rm web python /app/init.py --recommended --yes
docker compose run --rm web python /app/init.py --status --recommended
```

推荐组合包含版面分析和数学公式识别。若需本机专用 OCR，可任选以下命令。`--mirror` 切换支持镜像的下载源，运行程序仍来自 llama.cpp 官方发布页。

```bash
docker compose run --rm web python /app/init.py --models glm-ocr --mirror --yes
docker compose run --rm web python /app/init.py --models deepseek-ocr-2 --yes
docker compose run --rm web python /app/init.py --all --yes
```

离线安装时，按[离线文件布局](../README.md#离线安装)准备目录，确保容器用户能读取文件。以下命令只读挂载离线目录，缺失或校验失败时会提示，且不会改为联网下载。

```bash
docker compose run --rm -v "$PWD/offline-models:/offline:ro" web \
  python /app/init.py --all --source /offline --yes
```

安装完刷新页面，在“模型设置”里选择和测试引擎。专用模型可开启[内存充足时复用](resident.md)，容器内存上限也会参与判断。更新现有运行程序前请等识别任务结束。

## 4. 运行检查和数据位置

```bash
docker compose ps
docker compose logs --tail=80 web
docker compose exec web python /app/docker/healthcheck.py
docker compose exec web id
```

健康检查只访问容器回环地址上的设置接口。返回码 0 表示服务可响应。应用保留 Host 白名单与同源写入检查。网页应使用 `localhost` 或 `127.0.0.1`，同一次操作保持主机名与端口一致。

[Compose 配置](../compose.yaml) 使用命名卷 `ebkit_data` 挂载到 `/data`。若用 `docker compose -p NAME` 指定了项目名，通常卷名为 `NAME_data`。可以执行 `docker compose volumes` 或 `docker volume ls` 核实。容器不会自动导入宿主机已有的本地任务和模型。

| 容器路径 | 保存内容 |
| --- | --- |
| `/data/.ebkit-web/jobs/` | 上传副本、任务记录、检查点、转换结果、草稿、版本与导出 |
| `/data/.ebkit-web/models/` | 可选模型和推理程序 |
| `/data/.ebkit-web/settings.json` | 模型设置及可能存在的手填 API 密钥 |
| `/data/.env` | 可选的服务端环境配置 |

同一数据卷只运行一个写入任务或校订数据的工作台。多个工作台需要不同的项目名、端口和卷。若改用绑定挂载，请让容器用户 `10001:10001` 对专用数据目录有写权限。切勿挂载整个主目录、Docker 套接字或 SSH 密钥。浏览器中未同步的修改不在数据卷中，备份前请完成保存。

## 5. 不使用 Compose 时启动

以下命令创建另一个名为 `ebkit-data` 的卷，与前述 Compose 示例相互独立。两种启动方式共用默认端口，请选择一种。

```bash
docker build -t ebkit-web:local .
docker volume create ebkit-data
docker run -d --name ebkit-web --restart unless-stopped --init \
  -p 127.0.0.1:8765:8765 -v ebkit-data:/data \
  --cap-drop ALL --security-opt no-new-privileges:true ebkit-web:local

docker inspect --format '{{.State.Health.Status}}' ebkit-web
docker exec ebkit-web python /app/init.py --list
```

模型安装时将第 3 节中的 `docker compose run --rm web` 换成 `docker exec ebkit-web`。可用 `docker stop -t 30 ebkit-web` 停止，用 `docker start ebkit-web` 重新启动。升级镜像时先备份，停止并移除旧容器，然后使用同一个命名卷重新执行上述 `docker run`。

## 6. 备份、恢复和升级

**备份可能包含整本书、修订记录和明文密钥。** 建议把备份放在仓库外，限制目录权限。先确认卷名，避免误备份空卷。以下示例按默认 Compose 项目名操作。

```bash
export EBKIT_BACKUPS="$HOME/ebkit-backups"
mkdir -p "$EBKIT_BACKUPS"
chmod 700 "$EBKIT_BACKUPS"
export ARCHIVE="ebkit-data-$(date +%Y%m%d-%H%M%S).tgz"
docker volume inspect ebkit_data >/dev/null && docker compose stop web && \
docker run --rm -v ebkit_data:/data:ro -v "$EBKIT_BACKUPS:/backup" \
  python:3.12-slim-bookworm tar --numeric-owner -czf "/backup/$ARCHIVE" -C /data .
docker compose start web
```

恢复时先在新卷里验证。下面在同一个终端沿用 `ARCHIVE` 变量。另开终端时请先将它设置成实际的归档文件名。每次恢复选择未使用过的项目名。原卷和原服务保持独立。

```bash
export RESTORE_PROJECT="ebkit-restore-$(date +%Y%m%d%H%M%S)"
export RESTORE_VOLUME="${RESTORE_PROJECT}_data"
export EBKIT_BACKUPS="$HOME/ebkit-backups"
test -f "$EBKIT_BACKUPS/${ARCHIVE:?请先设置备份文件名}" && \
EBKIT_PORT=9001 docker compose -p "$RESTORE_PROJECT" create web && \
docker run --rm -v "$RESTORE_VOLUME:/data" -v "$EBKIT_BACKUPS:/backup:ro" \
  python:3.12-slim-bookworm tar --numeric-owner -xzf "/backup/$ARCHIVE" -C /data && \
EBKIT_PORT=9001 docker compose -p "$RESTORE_PROJECT" up -d
```

打开 [http://127.0.0.1:9001/](http://127.0.0.1:9001/) 检查任务、历史版本、成品和模型。保留恢复实例时继续使用同一项目名和端口。若不需要继续运行，可执行 `EBKIT_PORT=9001 docker compose -p "$RESTORE_PROJECT" down` 停止并保留恢复卷。

常规升级时，在完成备份并更新源码后执行以下命令。若之前指定过 `EBKIT_IMAGE`，先确认它指向本次要更新的镜像标签。

```bash
docker compose build --pull
docker compose up -d
docker compose ps
```

日常停止用 `docker compose stop web`。`docker compose down` 移除容器和网络，保留卷。**不要给日常停止命令加 `-v`**，这会删除任务、校订历史、成品、设置及已安装模型。停止过程中未完成的转换可以在下次启动后点“继续转换”。程序不会自动重发远程请求。

## 7. 排查问题

| 现象 | 检查方式 |
| --- | --- |
| 启动失败或健康检查报错 | 查看 `docker compose logs web`，检查宿主机端口、架构、磁盘空间与数据目录权限 |
| 浏览器返回 400 或 403 | 使用发布地址直接访问，勿混用不同主机名或端口。反向代理改写 Host 或 Origin 也会导致拒绝写入 |
| 容器里看不到原任务 | 核对项目名和命名卷。普通 Docker 示例和 Compose 示例使用不同卷 |
| 模型不可用 | 执行 `docker compose run --rm web python /app/init.py --status --all` 查看缺失项。显式检查缺失组件时返回非零退出码 |
| 专用 OCR 未常驻 | 检查 `docker compose exec web ebkit-ocr status` 的 `server`、可用内存及任务报告的 `local_notice` |
| 下载超时 | 使用公开镜像或第 3 节的离线安装。请勿将附带凭据的代理地址或下载链接写入镜像 |

## 8. 自动化验收

在已安装 Python 开发依赖的环境中，可用一个独立镜像运行[部署测试](../tests/integration/test_deployment.py)。测试创建临时 Compose 项目，验证非特权启动、健康状态、同源校验、合成 PDF 转换、离线初始化和重启后数据保留。

```bash
python -m pip install -e '.[web,dev,config]'
docker build -t ebkit-web:deploy-local .
EBKIT_TEST_IMAGE=ebkit-web:deploy-local python -m pytest tests/integration/test_deployment.py -v
```

[持续集成工作流](../.github/workflows/ci.yml) 在推送和合并请求时运行 Python 3.10 与 3.12 测试、Chromium 交互回归、安装包验证和 Docker 冒烟测试。
