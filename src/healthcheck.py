"""容器健康检查：探测本机 Web 端口是否响应。

WEB_PORT 可能是 80（qnet 模式直接对外），也可能因为无法绑定低端口
回退到 8080，所以按顺序尝试而不是写死一个端口。
"""
from __future__ import annotations

import os
import sys
import urllib.request


def main() -> int:
    candidates = [os.environ.get("WEB_PORT", "8080"), "8080", "80"]
    tried: list[str] = []
    for port in candidates:
        port = str(port or "").strip()
        if not port or port in tried:
            continue
        tried.append(port)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/login", timeout=3)
            return 0
        except Exception:
            continue
    return 1


if __name__ == "__main__":
    sys.exit(main())
