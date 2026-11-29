"""FakeTransport 真实单测：预设响应有序返回、调用序列可追、耗尽即报错。"""
from __future__ import annotations

import time

import pytest

from transport import FakeResponse, FakeTransport


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("FakeTransport 单测中禁止调用真实 time.sleep")

    monkeypatch.setattr(time, "sleep", forbid)


def test_responses_return_in_order_and_calls_are_recorded() -> None:
    transport = FakeTransport(
        [
            FakeResponse(status=200, body="first"),
            {"status": 201, "body": "second", "headers": {"X-Test": "1"}},
            204,
            "plain-ok",
        ]
    )
    assert transport.remaining == 4

    a = transport.send({"method": "GET", "url": "/a", "headers": {"K": "v"}})
    b = transport.send(method="POST", url="/b", body="payload")
    c = transport.send({"url": "/c"})
    d = transport.send({"url": "/d"})

    assert (a.status, a.body) == (200, "first")
    assert (b.status, b.body, b.headers) == (201, "second", {"X-Test": "1"})
    assert (c.status, c.body) == (204, "")
    assert (d.status, d.body) == (200, "plain-ok")

    assert transport.remaining == 0
    assert [call["url"] for call in transport.calls] == ["/a", "/b", "/c", "/d"]
    assert transport.calls[0] == {
        "method": "GET",
        "url": "/a",
        "headers": {"K": "v"},
    }
    assert transport.calls[1]["body"] == "payload"


def test_exhausted_transport_raises_instead_of_faking_success() -> None:
    transport = FakeTransport([200])
    assert transport.send({"url": "/once"}).status == 200

    with pytest.raises(RuntimeError, match="耗尽"):
        transport.send({"url": "/twice"})
    assert len(transport.calls) == 2  # 失败调用同样留痕


def test_reset_and_json_helper() -> None:
    transport = FakeTransport([{"status": 200, "body": '{"ok": true}'}])
    response = transport.send({"url": "/json"})
    assert response.json() == {"ok": True}

    transport.reset()
    assert transport.remaining == 1
    assert transport.calls == []
    assert transport.send({"url": "/json-again"}).json() == {"ok": True}

    transport.set_responses([500, "new"])
    assert transport.remaining == 2
    assert transport.send({"url": "/new"}).status == 500
