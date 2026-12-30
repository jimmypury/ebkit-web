"""容器健康检查：只通过回环地址请求已启动的 Web 服务。"""
from __future__ import annotations

import json
import os
import sys
import urllib.request


def main() -> int:
    try:
        port = int(os.environ.get('EBKIT_PORT', '8765'))
        if not 1 <= port <= 65535:
            return 2
        request = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/settings',
            headers={'Host': f'127.0.0.1:{port}'},
        )
        # 不继承 HTTP(S)_PROXY，避免回环健康检查被转发到外部代理。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=4) as response:
            if response.status != 200:
                return 1
            data = json.load(response)
    except Exception:
        return 1
    return 0 if isinstance(data, dict) and isinstance(data.get('revision'), str) else 1


if __name__ == '__main__':
    sys.exit(main())
