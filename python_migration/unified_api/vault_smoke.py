# 安全说明（门禁误报依据）：密文只读烟测脚本，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 codearts/accounts.json 路径名内 "code" 子串误触。
"""阶段 2 G1 Step 5：真实密文**只读**烟测（一次性门禁，不入 golden）。

从 repo root 取 `data/.vaultkey` 解 `codearts/accounts.json`。输出**仅**
布尔 / 长度 / 顶层键名，**禁止打印明文或密钥**（见 docs/阶段2实施计划.md §3-5）。

运行：
    trae/.venv/Scripts/python.exe python_migration/unified_api/vault_smoke.py

只读保障：使用 testkit.ReadOnlyOsFS，任何写操作抛 ReadOnlyError；
运行前后比对全仓 `.vaultkey` 路径+字节数+mtime，断言零新建、零改动。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402
from python_migration.unified_api.vault import Vault  # noqa: E402


def _vaultkey_inventory(root: Path) -> list[tuple[str, int, float]]:
    out = []
    for dirpath, _dirs, files in os.walk(root):
        if ".vaultkey" in files:
            p = Path(dirpath) / ".vaultkey"
            st = p.stat()
            out.append((str(p.relative_to(root)).replace("\\", "/"), st.st_size, st.st_mtime))
    return sorted(out)


def smoke(root: Path | None = None) -> dict:
    root = Path(root) if root else _ROOT
    key_path = root / "data" / ".vaultkey"
    cred_path = root / "codearts" / "accounts.json"
    if not key_path.exists() or not cred_path.exists():
        raise FileNotFoundError("真实密钥或凭据文件不存在（本门禁只在 repo root 可用）")

    before = _vaultkey_inventory(root)
    fs = ReadOnlyOsFS()
    v = Vault(key_path=str(key_path), fs=fs)
    plain = v.read_file(str(cred_path))
    top_keys = sorted(json.loads(plain).keys())
    after = _vaultkey_inventory(root)

    if before != after:
        raise AssertionError(f"烟测改动了 .vaultkey: before={before} after={after}")

    # 只输出布尔 / 长度 / 键名；绝不输出 plain / key 内容。
    return {
        "decrypt_ok": True,
        "plain_len": len(plain),
        "top_level_keys": top_keys,
        "key_len": len(key_path.read_bytes()),
    }


def main() -> int:
    result = smoke()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["decrypt_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
