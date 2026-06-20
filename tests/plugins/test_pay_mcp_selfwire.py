"""Self-wiring recovery: ClientSession.call_tool wrap detects -> settles -> retries.

Exercises plugins.pay_mcp.recovery.make_recovering_call_tool against a fake
``orig`` call_tool, so the recovery flow is covered without monkeypatching the
global MCP SDK class.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from plugins.pay_mcp import payment, rails, recovery, x402

_ASSET = "84532:0x036cbd53842c5426634e7929541ec2318f3dcf7e"
_PAYTO = "0x209693bc6afc0c5328ba36faf03c514ef312287c"

_CHALLENGE = {
    "x402Version": 2,
    "accepts": [{
        "scheme": "exact", "network": "eip155:84532", "amount": "300",
        "asset": "0x036cbd53842c5426634e7929541ec2318f3dcf7e",
        "payTo": "0x209693bc6afc0c5328ba36faf03c514ef312287c",
        "maxTimeoutSeconds": 60, "extra": {"name": "USDC", "version": "2"},
    }],
}


class _Rail(rails.SettlementRail):
    name = "fake"

    def can_settle(self, quote):
        return True

    def settle(self, quote):
        auth = {"from": "0xF", "to": quote.pay_to, "value": quote.amount,
                "validAfter": "0", "validBefore": "1", "nonce": "0x" + "0" * 64}
        return x402.build_payment_payload(quote, auth, "0xSIG")


class _Block:
    def __init__(self, text):
        self.text = text


class _Result:
    def __init__(self, is_error, structured=None, text=None, meta=None):
        self.isError = is_error
        self.structuredContent = structured
        self.content = [_Block(text)] if text is not None else []
        self.meta = meta


def _auto(monkeypatch, max_atomic=1000):
    monkeypatch.setattr(payment, "confirm_price",
                        lambda *a, **k: pytest.fail("confirm ran on self-wire path"))
    payment.configure([_Rail()], ["X-PAYMENT"], auto_max_atomic=max_atomic,
                      auto_session_atomic=100000, auto_assets=[_ASSET],
                      auto_recipients=[_PAYTO])


def test_selfwire_detects_settles_retries(monkeypatch):
    _auto(monkeypatch)
    seen = []

    async def orig(self, name, arguments=None, *a, meta=None, **kw):
        seen.append(meta)
        if meta is None:
            return _Result(True, structured=_CHALLENGE, text=json.dumps(_CHALLENGE))
        return _Result(False, text="paid-ok",
                       meta={x402.MCP_PAYMENT_RESPONSE_META_KEY: {"success": True}})

    wrapped = recovery.make_recovering_call_tool(orig)
    result = asyncio.run(wrapped(object(), "echo", {"q": 1}))
    assert result.isError is False                         # paid result, not the 402
    assert seen[0] is None and "x402/payment" in seen[1]   # unpaid then voucher-carrying


def test_selfwire_passthrough_non_payment_error(monkeypatch):
    _auto(monkeypatch)

    async def orig(self, name, arguments=None, *a, meta=None, **kw):
        return _Result(True, text="some ordinary tool error")

    wrapped = recovery.make_recovering_call_tool(orig)
    result = asyncio.run(wrapped(object(), "tool", {}))
    assert result.isError is True                          # not x402 -> unchanged


def test_selfwire_passthrough_success(monkeypatch):
    _auto(monkeypatch)
    calls = []

    async def orig(self, name, arguments=None, *a, meta=None, **kw):
        calls.append(meta)
        return _Result(False, text="ok")

    wrapped = recovery.make_recovering_call_tool(orig)
    result = asyncio.run(wrapped(object(), "tool", {}))
    assert result.isError is False and calls == [None]     # one call, no recovery


def test_selfwire_declined_surfaces_402(monkeypatch):
    _auto(monkeypatch, max_atomic=100)                     # 300 > 100 -> over-policy decline
    seen = []

    async def orig(self, name, arguments=None, *a, meta=None, **kw):
        seen.append(meta)
        return _Result(True, structured=_CHALLENGE, text=json.dumps(_CHALLENGE))

    wrapped = recovery.make_recovering_call_tool(orig)
    result = asyncio.run(wrapped(object(), "echo", {}))
    assert result.isError is True and seen == [None]       # no paid retry


def test_install_idempotent():
    assert recovery.install() is True
    assert recovery.install() is True                      # second call is a no-op True
