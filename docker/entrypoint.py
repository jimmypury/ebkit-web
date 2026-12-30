"""ebkit-web 容器独立启动入口。

调用 ``ebkit.web.server.create_app`` 启动服务，保留 Host 白名单与同源写请求校验。
普通本机命令 ``ebkit-web`` 保持只监听 127.0.0.1:8765；容器需要监听容器网卡才能通过
Docker 发布端口访问，因此单独在此配置。非 ``serve`` 命令会原样 exec，
例如 ``docker compose run --rm web python /app/init.py --status``。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

DEFAULT_HOST = '0.0.0.0'
DEFAULT_PORT = 8765
DEFAULT_DATA_DIR = '/data/.ebkit-web'
DEFAULT_ENV_FILE = '/data/.env'


def _env(name: str, fallback: str) -> str:
    return os.environ.get(name, '').strip() or fallback


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError('端口必须是 1 至 65535 的整数') from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError('端口必须是 1 至 65535 的整数')
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='entrypoint.py',
        description='ebkit-web 容器入口。不带命令或使用 serve 时启动 Web 服务；其他命令原样执行。',
    )
    parser.add_argument('--host', default=_env('EBKIT_HOST', DEFAULT_HOST),
                        help='监听地址，默认取 EBKIT_HOST（容器内为 0.0.0.0）')
    parser.add_argument('--port', type=_port, default=_env('EBKIT_PORT', str(DEFAULT_PORT)),
                        help='监听端口，默认取 EBKIT_PORT（8765）')
    parser.add_argument('--data-dir', type=Path,
                        default=Path(_env('EBKIT_DATA_DIR', DEFAULT_DATA_DIR)),
                        help='任务、设置与模型所在目录，默认 /data/.ebkit-web')
    parser.add_argument('--env-file', type=Path,
                        default=Path(_env('EBKIT_ENV_FILE', DEFAULT_ENV_FILE)),
                        help='可选的 API_URL/API_KEY 环境文件，默认 /data/.env')
    return parser


def serve(host: str, port: int, data_dir: Path, env_file: Path) -> None:
    import uvicorn

    from ebkit.web.server import create_app

    app = create_app(data_dir, env_file)
    uvicorn.run(app, host=host, port=port, proxy_headers=False, access_log=False)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] != 'serve' and not args[0].startswith('-'):
        os.execvp(args[0], args)
    if args and args[0] == 'serve':
        args = args[1:]
    options = build_parser().parse_args(args)
    serve(options.host, options.port, options.data_dir, options.env_file)


if __name__ == '__main__':
    main()
