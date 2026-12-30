# 运行镜像基于受支持的 Python 3.12（Debian bookworm）精简镜像。
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONSAFEPATH=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# RapidOCR 依赖的 OpenCV wheel 在运行时加载 libGL 与 GLib；精简镜像不包含它们。
# 可选 EBKIT_PUBLIC_DEBIAN 只接受无凭据的公开 Debian 镜像基址（如 https://mirrors.example.cn），
# 默认直接从 deb.debian.org 安装；不读取宿主代理或私有软件源配置。
ARG EBKIT_PUBLIC_DEBIAN
RUN if [ -n "${EBKIT_PUBLIC_DEBIAN:-}" ]; then \
        sed -i "s|http://deb.debian.org|${EBKIT_PUBLIC_DEBIAN%/}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

# 默认使用官方 PyPI。受网络限制时可用 --build-arg EBKIT_PUBLIC_PYPI=... 指定公开镜像源，
# 只允许不带用户名、密码或令牌的公开地址；不会读取宿主的 pip 索引环境变量或 pip 配置。
ARG EBKIT_PUBLIC_PYPI
RUN if [ -n "${EBKIT_PUBLIC_PYPI:-}" ]; then \
        python -m pip install --no-cache-dir --index-url "$EBKIT_PUBLIC_PYPI" '.[web]'; \
    else \
        python -m pip install --no-cache-dir '.[web]'; \
    fi \
    && rm -rf /app/src /app/build

COPY init.py ./
COPY docker/ ./docker/
RUN chmod -R a+rX /app

# 非特权用户（uid/gid 10001）拥有唯一持久化目录 /data；镜像内代码与依赖保持只读。
# 运行阶段不保留源码树，入口和 init.py 只使用 site-packages 中安装好的 ebkit。
RUN groupadd --gid 10001 ebkit \
    && useradd --uid 10001 --gid 10001 --home-dir /home/ebkit --create-home \
       --shell /usr/sbin/nologin ebkit \
    && mkdir -p /data \
    && chown ebkit:ebkit /data

# 容器入口默认在容器网卡监听 0.0.0.0:8765；普通本机命令 ebkit-web 仍只监听 127.0.0.1。
# 数据、配置和模型全部落在 /data，挂载命名卷后可跨升级和重启保留。
ENV HOME=/home/ebkit \
    EBKIT_HOST=0.0.0.0 \
    EBKIT_PORT=8765 \
    EBKIT_DATA_DIR=/data/.ebkit-web \
    EBKIT_ENV_FILE=/data/.env \
    EBKIT_LAYOUT_DIR=/data/.ebkit-web/models \
    EBKIT_FORMULA_DIR=/data/.ebkit-web/models \
    EBKIT_OCR_DIR=/data/.ebkit-web/models/ocr

USER ebkit
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8765
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "/app/docker/healthcheck.py"]

ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
CMD ["serve"]
