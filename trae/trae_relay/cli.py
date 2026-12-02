"""Console entry point for the installed ``trae-relay`` package.

Order matters: UPSTREAM_MODE is fixed before any relay module is imported,
the working directory is pinned to the repository root so relative data/
paths do not drift, and stdout/stderr are redirected before uvicorn imports.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    # 1. 本机 Trae CN 账号在 remote 通道下无模型权限，必须走 IDE Agent 通道。
    os.environ.setdefault("UPSTREAM_MODE", "ide")

    # 2. cli.py 位于 B/trae_relay/，上两级即仓库根目录（data/ 的相对基准）。
    BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.chdir(BASE)
    if BASE not in sys.path:
        sys.path.insert(0, BASE)

    # 3. 重定向必须在 import uvicorn 之前完成，导入期日志也要落盘。
    os.makedirs("data", exist_ok=True)
    log = open(os.path.join("data", "server.err.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = log
    sys.stderr = log

    import uvicorn  # noqa: E402

    run_kwargs = {
        "host": "127.0.0.1",
        "port": 8000,
        "log_level": "warning",
        "access_log": False,
    }
    # Only used by the non-stopping stage-A gate; production keeps port 8000.
    test_port = os.environ.get("TRAE_RELAY_TEST_PORT")
    if test_port:
        run_kwargs["port"] = int(test_port)

    uvicorn.run("trae_relay.main:app", **run_kwargs)


if __name__ == "__main__":
    main()
