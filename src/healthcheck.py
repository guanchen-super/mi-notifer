"""容器健康检查：探测本机 Web 端口，并确认调度器仍在产出检测结果。

WEB_PORT 可能是 80（qnet 模式直接对外），也可能因为无法绑定低端口
回退到 8080，所以按顺序尝试而不是写死一个端口。

只看端口是否响应是不够的：Web 线程活着、调度线程卡死时容器依然 healthy，
只能等 24 小时一次的心跳推送才发现。所以改探 /healthz，它会返回"最近一次
检测距今多久"，超过阈值直接返回 503。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


def _probe(port: str) -> tuple[bool, str]:
    """返回 (是否健康, 失败原因)"""
    url = f"http://127.0.0.1:{port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            status = resp.status
            body = resp.read(4096)
    except urllib.error.HTTPError as exc:
        # 不健康时服务返回 503 + JSON 说明，原因在响应体里
        status = exc.code
        body = exc.read() or b""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

    try:
        data = json.loads(body.decode("utf-8", "replace")) if body else {}
    except ValueError:
        # 端口活着但响应不是 JSON（例如旧版本没有 /healthz），按健康处理
        return (status < 400), f"HTTP {status}"
    if status < 400 and data.get("ok", True):
        return True, ""
    if data.get("age_seconds") is not None:
        return False, (
            f"最近一次检测在 {data['age_seconds']} 秒前"
            f"（阈值 {data.get('stale_after_seconds')} 秒），调度器可能已停止"
        )
    return False, f"HTTP {status}"


def main() -> int:
    candidates = [os.environ.get("WEB_PORT", "8080"), "8080", "80"]
    tried: list[str] = []
    last_error = ""
    for port in candidates:
        port = str(port or "").strip()
        if not port or port in tried:
            continue
        tried.append(port)
        ok, error = _probe(port)
        if ok:
            return 0
        last_error = error or last_error
    if last_error:
        print(f"健康检查失败：{last_error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
