"""Guard the account header that lets the unified gateway label Trae requests."""

from trae_relay.main import _account_header, _sse_headers


def test_sse_headers_without_account_keeps_legacy_shape():
    assert "X-Trae-Account" not in _sse_headers()
    assert "X-Trae-Account" not in _sse_headers("")


def test_account_header_uses_bound_account_id():
    headers = _account_header({"_account_id": "2091742335607939"})
    assert headers["X-Trae-Account"] == "2091742335607939"


def test_account_header_tolerates_missing_or_blank_options():
    assert "X-Trae-Account" not in _account_header(None)
    assert "X-Trae-Account" not in _account_header({})
    assert "X-Trae-Account" not in _account_header({"_account_id": "   "})
