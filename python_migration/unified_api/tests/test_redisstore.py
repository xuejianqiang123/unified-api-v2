"""G3d redisstore A 岛单测：normalizeURL/bindKey 逐字、Noop 六方法。"""
from __future__ import annotations

import pytest

from python_migration.unified_api import redisstore as r


@pytest.mark.parametrize("url,token,expected", [
    ("rediss://default:tok@host:6379", "ignored", "rediss://default:tok@host:6379"),
    ("redis://default:tok@host:6379", "ignored", "redis://default:tok@host:6379"),
    ("https://foo.upstash.io", "tok", "rediss://default:tok@foo.upstash.io:6379"),
    ("foo.upstash.io", "tok", "rediss://default:tok@foo.upstash.io:6379"),
    ("https://foo.upstash.io/api", "t", "rediss://default:t@foo.upstash.io/api:6379"),
    ("foo.upstash.io", "", "rediss://default:@foo.upstash.io:6379"),
])
def test_normalize_url_matches_go(url, token, expected):
    assert r.normalize_url(url, token) == expected


def test_normalize_url_prefix_length_guard():
    # Go 条件 len>=8 且前缀 rediss:/ / redis:/；短串不得切片越界
    assert r.normalize_url("redis:", "t") == "rediss://default:t@redis::6379"
    assert r.normalize_url("rediss://h", "t") == "rediss://h"


@pytest.mark.parametrize("key,expected", [
    ("abc", "wb2api:bind:abc"),
    ("", "wb2api:bind:"),
    ("会话键", "wb2api:bind:会话键"),
])
def test_bind_key(key, expected):
    assert r.bind_key(key) == expected


def test_constants_match_go():
    assert r.BIND_PREFIX == "wb2api:bind:"
    assert r.STATE_KEY == "wb2api:state"
    assert r.KEY_TTL_SECONDS == 7 * 24 * 3600
    assert r.WRITE_CONCURRENCY_LIMIT == 8
    assert r.READ_TIMEOUT_SECONDS == 3.0


def test_noop_methods_and_protocol():
    n = r.Noop()
    assert isinstance(n, r.Store)
    n.set_bind("k", "u", 1.0)
    n.del_bind("k")
    n.save_state(b"{}")
    assert n.load_binds() is None
    assert n.load_state() == (None, False)
    assert n.close() is None
