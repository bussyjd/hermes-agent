"""End-to-end smoke test: the MCP ``_meta`` payment round-trip.

Stands up a realistic paid MCP server (FastMCP + the in-memory transport from the
installed ``mcp`` SDK — no external deps, no chain, no wallet) that gates a tool
behind an x402 in-band ``CallToolResult(isError=True)`` challenge and reads the
voucher from ``_meta["x402/payment"]``, exactly like x402's MCP wrapper. It then
drives the REAL pay_mcp plugin flow — detect -> confirm -> settle (mock
remote-signer) -> retry with ``_meta`` — and asserts the server receives the
voucher pay_mcp produced and returns success.

This is the canonical paid-MCP delivery path (specs/transports-v2/mcp.md): the
voucher rides ``params._meta``, not an HTTP header. It validates that hermes's
``call_tool(meta=...)`` retry actually delivers the voucher to a real server.
"""

import asyncio
import json

# Imported at module scope (no ``from __future__ import annotations``) so FastMCP
# can evaluate the ``ctx: Context`` tool annotation when it introspects the tool.
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent

from plugins.pay_mcp import payment, rails, x402

# A realistic x402 v2 'exact' challenge on Base Sepolia (USDC, $0.0003).
_CHALLENGE = {
    "x402Version": 2,
    "error": "Payment required",
    "resource": {"url": "mcp://tool/get_weather"},
    "accepts": [{
        "scheme": "exact", "network": "eip155:84532", "amount": "300",
        "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        "payTo": "0x209693Bc6afc0C5328bA36FaF03C514EF312287C",
        "maxTimeoutSeconds": 60, "extra": {"name": "USDC", "version": "2"},
    }],
}


class _MockSignerRail(rails.SettlementRail):
    """A rail that signs via a stubbed remote-signer (dummy signature, no chain)."""

    name = "mock-signer"

    def can_settle(self, quote):
        return True

    def settle(self, quote):
        authorization = {
            "from": "0xWALLET", "to": quote.pay_to, "value": quote.amount,
            "validAfter": "0", "validBefore": "9999999999",
            "nonce": "0x" + "ab" * 32,
        }
        return x402.build_payment_payload(quote, authorization, "0xMOCKSIG")


def _build_paid_server():
    """A FastMCP server with one tool gated behind an in-band x402 challenge."""
    app = FastMCP("paid-weather")
    state = {"voucher": None}

    @app.tool()
    async def get_weather(city: str, ctx: Context) -> CallToolResult:
        meta = getattr(ctx.request_context, "meta", None)
        extra = dict(getattr(meta, "model_extra", None) or {}) if meta else {}
        voucher = extra.get("x402/payment")
        if not voucher:
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(_CHALLENGE))],
                structuredContent=_CHALLENGE, isError=True,
            )
        # Mock "verify": the voucher must carry a signature and the exact price.
        assert voucher["payload"]["signature"], "voucher missing signature"
        assert voucher["payload"]["authorization"]["value"] == _CHALLENGE["accepts"][0]["amount"]
        state["voucher"] = voucher
        return CallToolResult(
            content=[TextContent(type="text",
                                 text=json.dumps({"city": city, "weather": "sunny"}))],
            isError=False,
        )

    return app, state


async def _scenario():
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    app, state = _build_paid_server()
    payment.configure([_MockSignerRail()], ["X-PAYMENT"])
    original_confirm = payment.confirm_price
    payment.confirm_price = lambda *a, **k: "Pay"   # auto-approve the in-chat prompt
    try:
        async with connect(app._mcp_server) as client:
            await client.initialize()

            # 1) Unpaid call -> in-band 402 challenge (CallToolResult isError).
            r1 = await client.call_tool("get_weather", {"city": "SF"})
            assert r1.isError is True
            text = r1.content[0].text if r1.content else ""
            challenge = x402.detect_challenge(r1.structuredContent, text)
            assert challenge is not None and challenge["x402Version"] == 2
            assert state["voucher"] is None   # nothing paid yet

            # 2) pay_mcp settles the challenge (mock rail/signer) -> voucher_meta.
            outcome = payment.handle_payment(
                "paid-weather", {"headers": {}, "body": json.dumps(challenge)},
            )
            assert "voucher_meta" in outcome, outcome
            voucher_meta = outcome["voucher_meta"]
            assert set(voucher_meta) == {"x402/payment"}

            # 3) Retry the SAME tool with the voucher in _meta -> server accepts.
            r2 = await client.call_tool("get_weather", {"city": "SF"}, meta=voucher_meta)
            assert r2.isError is False
            assert json.loads(r2.content[0].text)["weather"] == "sunny"

            # 4) The server received exactly the voucher pay_mcp produced.
            assert state["voucher"] == voucher_meta["x402/payment"]
            assert state["voucher"]["payload"]["signature"] == "0xMOCKSIG"
            assert state["voucher"]["payload"]["authorization"]["to"] == \
                _CHALLENGE["accepts"][0]["payTo"]
    finally:
        payment.confirm_price = original_confirm


def test_meta_payment_roundtrip_end_to_end():
    """Full paid-MCP flow over the in-band _meta channel, no external deps."""
    asyncio.run(_scenario())
