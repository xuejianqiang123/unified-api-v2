"""workbuddy chat 出站鉴权头判据（2026-12-10 100% 502 根因之二）。

Go headers.go:227-238 ChatHeaders 叠加：
- AccessToken 非空 → Authorization: Bearer <at>；空 → X-No-Authorization:1
- UID 非空 → X-User-Id；空 → X-No-User-Id:1
Python 移植只取 business_headers（CommonHeaders 不含鉴权头）→ 上游 APISIX 401。
本文件锁这两组分支，纯函数零网络。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import auth, workbuddy_client  # noqa: E402


def _a(*, uid: str = "u-1", token: str = "tok-1") -> auth.Auth:
    a = auth.Auth()
    a.uid = uid
    a.access_token = token
    a.realm = "cn"
    a.domain = "www.codebuddy.cn"
    return a


def test_v1_bearer_when_token():
    h = workbuddy_client.chat_headers_for(_a(token="tok-xyz"))
    assert h.get("Authorization") == "Bearer tok-xyz"
    assert "X-No-Authorization" not in h


def test_v2_no_auth_marker_when_empty_token():
    h = workbuddy_client.chat_headers_for(_a(token=""))
    assert h.get("X-No-Authorization") == "1"
    assert "Authorization" not in h


def test_v3_user_id_when_uid():
    h = workbuddy_client.chat_headers_for(_a(uid="u-42"))
    assert h.get("X-User-Id") == "u-42"
    assert "X-No-User-Id" not in h


def test_v4_no_user_marker_when_empty_uid():
    h = workbuddy_client.chat_headers_for(_a(uid=""))
    assert h.get("X-No-User-Id") == "1"
    assert "X-User-Id" not in h


def test_v5_no_refresh_token_in_chat():
    """安全红线：chat 头族绝不携带 refresh token。"""
    a = _a()
    a.refresh_token = "refresh-secret"
    h = workbuddy_client.chat_headers_for(a)
    assert "X-Refresh-Token" not in h
