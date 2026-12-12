"""仅供离线套件子进程使用。MockTransport 和进程内 ASGI 测试保持原样。"""
import os
from pathlib import Path
import runpy
import sys

import httpx


def reject_network(self, request):
    raise httpx.ConnectError("离线测试没有为该请求提供模拟响应", request=request)


async def reject_async_network(self, request):
    reject_network(self, request)


if __name__ == "__main__":
    if os.environ.get("MEDIAFLOW_ISOLATED_TEST") != "1":
        raise SystemExit("仅允许在隔离环境运行")
    httpx.HTTPTransport.handle_request = reject_network
    httpx.AsyncHTTPTransport.handle_async_request = reject_async_network
    sys.argv = sys.argv[1:]
    sys.path[0] = str(Path(sys.argv[0]).resolve().parent)
    runpy.run_path(sys.argv[0], run_name="__main__")
