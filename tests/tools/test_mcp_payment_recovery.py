"""Tests for the generic MCP payment-recovery core (tools/mcp_tool.py).

Covers the protocol-agnostic settle/retry path: channel dispatch (MCP _meta vs
HTTP header), decline-vs-fault breaker handling, the per-server reject cooldown
(double-charge guard), and the 402-detection helpers.
"""

from __future__ import annotations

import json

import httpx
import pytest

import tools.mcp_tool as m
import tools.payment_hook as ph


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def test_payment_required_response_detects_and_unwraps_402():
    resp = httpx.Response(402, request=httpx.Request("POST", "http://x"))
    err = httpx.HTTPStatusError("402", request=resp.request, response=resp)
    assert m._payment_required_response(err) is resp
    # unwrap a wrapped exception chain
    try:
        try:
            raise err
        except Exception as inner:
            raise RuntimeError("wrap") from inner
    except Exception as outer:
        assert m._payment_required_response(outer) is resp


def test_payment_required_response_ignores_non_402():
    ok = httpx.Response(200, request=httpx.Request("POST", "http://x"))
    assert m._payment_required_response(
        httpx.HTTPStatusError("200", request=ok.request, response=ok)) is None
    assert m._payment_required_response(ValueError("nope")) is None


def test_result_has_payment_challenge():
    assert m._result_has_payment_challenge(json.dumps({"_payment_challenge": {}})) is True
    assert m._result_has_payment_challenge(json.dumps({"result": "ok"})) is False
    assert m._result_has_payment_challenge("not json") is False


# --------------------------------------------------------------------------- #
# _settle_and_retry
# --------------------------------------------------------------------------- #

@pytest.fixture
def srv():
    """A registered MCPServerTask + clean breaker/cooldown state."""
    s = m.MCPServerTask("paidsrv")
    with m._lock:
        m._servers["paidsrv"] = s
    m._payment_rejected_until.clear()
    m._server_error_counts.pop("paidsrv", None)
    yield s


@pytest.fixture
def track(monkeypatch):
    calls = {"bump": [], "reset": []}
    monkeypatch.setattr(m, "_bump_server_error", lambda n: calls["bump"].append(n))
    monkeypatch.setattr(m, "_reset_server_error", lambda n: calls["reset"].append(n))
    return calls


def _set_handler(monkeypatch, fn):
    ph.register_payment_recovery(fn, None)


CHALLENGE = {"headers": {}, "body": json.dumps({"accepts": [{"scheme": "exact"}]})}


def test_no_handler_falls_through(srv, monkeypatch):
    ph.register_payment_recovery(None, None)
    assert m._settle_and_retry("paidsrv", CHALLENGE, lambda: "x", "op", "meta") is None


def test_handler_empty_falls_through(srv, monkeypatch, track):
    _set_handler(monkeypatch, lambda s, c: {})
    assert m._settle_and_retry("paidsrv", CHALLENGE, lambda: "x", "op", "meta") is None
    assert track["bump"] == []


def test_decline_surfaces_without_tripping_breaker(srv, monkeypatch, track):
    _set_handler(monkeypatch, lambda s, c: {"error": "declined by user", "declined": True})
    out = json.loads(m._settle_and_retry("paidsrv", CHALLENGE, lambda: "x", "op", "meta"))
    assert out["payment_required"] is True and "declined" in out["error"].lower()
    assert track["bump"] == []          # user decline is NOT a server fault


def test_settle_failure_trips_breaker(srv, monkeypatch, track):
    _set_handler(monkeypatch, lambda s, c: {"error": "signer down"})   # not declined
    m._settle_and_retry("paidsrv", CHALLENGE, lambda: "x", "op", "meta")
    assert track["bump"] == ["paidsrv"]


def test_meta_channel_injects_call_meta_and_succeeds(srv, monkeypatch, track):
    voucher = {"x402/payment": {"x402Version": 2}}
    _set_handler(monkeypatch, lambda s, c: {"voucher_meta": voucher, "voucher_headers": {}})
    seen = {}

    def retry():
        seen["meta"] = srv._oneshot_call_meta     # set during the retry window
        return json.dumps({"result": "ok"})

    out = m._settle_and_retry("paidsrv", CHALLENGE, retry, "op", "meta")
    assert json.loads(out) == {"result": "ok"}
    assert seen["meta"] == voucher                # meta channel used
    assert srv._oneshot_call_meta is None         # cleared after
    assert track["reset"] == ["paidsrv"]


def test_header_channel_injects_payment_header(srv, monkeypatch, track):
    headers = {"X-PAYMENT": "b64voucher"}
    _set_handler(monkeypatch, lambda s, c: {"voucher_meta": {}, "voucher_headers": headers})
    seen = {}

    def retry():
        seen["hdr"] = srv._oneshot_payment_header
        return json.dumps({"result": "ok"})

    m._settle_and_retry("paidsrv", CHALLENGE, retry, "op", "header")
    assert seen["hdr"] == headers
    assert srv._oneshot_payment_header is None


def test_cooldown_blocks_immediate_reattempt(srv, monkeypatch, track):
    called = {"n": 0}

    def handler(s, c):
        called["n"] += 1
        return {"voucher_meta": {"x402/payment": {}}, "voucher_headers": {}}

    _set_handler(monkeypatch, handler)
    m._payment_rejected_until["paidsrv"] = m.time.monotonic() + 999
    out = json.loads(m._settle_and_retry("paidsrv", CHALLENGE, lambda: "x", "op", "meta"))
    assert out["non_retriable"] is True
    assert called["n"] == 0          # handler never invoked during cooldown


def test_retry_402_arms_cooldown(srv, monkeypatch, track):
    _set_handler(monkeypatch, lambda s, c: {"voucher_meta": {"x402/payment": {}}, "voucher_headers": {}})
    resp = httpx.Response(402, request=httpx.Request("POST", "http://x"))

    def retry():
        raise httpx.HTTPStatusError("402", request=resp.request, response=resp)

    out = json.loads(m._settle_and_retry("paidsrv", CHALLENGE, retry, "op", "meta"))
    assert out["non_retriable"] is True
    assert "paidsrv" in m._payment_rejected_until      # cooldown armed
    assert track["bump"] == ["paidsrv"]


def test_retry_non_402_failure_also_arms_cooldown(srv, monkeypatch, track):
    """Lost-payment guard: an ambiguous post-charge failure must not be retriable."""
    _set_handler(monkeypatch, lambda s, c: {"voucher_meta": {"x402/payment": {}}, "voucher_headers": {}})

    def retry():
        raise httpx.ReadTimeout("connection dropped after POST")

    out = json.loads(m._settle_and_retry("paidsrv", CHALLENGE, retry, "op", "meta"))
    assert out["non_retriable"] is True
    assert "paidsrv" in m._payment_rejected_until


def test_repeat_challenge_result_arms_cooldown(srv, monkeypatch, track):
    _set_handler(monkeypatch, lambda s, c: {"voucher_meta": {"x402/payment": {}}, "voucher_headers": {}})

    def retry():
        return json.dumps({"error": "still 402", "_payment_challenge": {"accepts": []}})

    out = json.loads(m._settle_and_retry("paidsrv", CHALLENGE, retry, "op", "meta"))
    assert out["non_retriable"] is True
    assert "paidsrv" in m._payment_rejected_until
