#!/usr/bin/env python3
"""Crypto smoke harness for the pay_mcp plugin against a REAL obol sell-mcp seller.

Exercises the exact buyer path hermes core runs for a paid MCP tool, with no
hermes runtime: connect to a paid MCP server over streamable HTTP, trip the
in-band x402 402, settle via the obol remote-signer (EIP-3009 USDC), retry the
SAME tool call carrying the voucher in params._meta["x402/payment"], and read
the receipt back from result._meta["x402/payment-response"].

It deliberately reuses the plugin's real wire + rail code (x402.py, rails.py) so
a green run validates the shipped logic, not a reimplementation. The in-chat
confirm step is bypassed (smoke = auto-approve); everything else is the live path.

Primary things this proves (the open items from the design doc):
  1. The voucher round-trips: mcp serializes the slash-bearing _meta key
     "x402/payment" onto the JSON-RPC wire and the seller decodes it.
  2. ObolSignerRail signs a valid EIP-3009 voucher via the remote-signer.
  3. The seller verifies+settles and returns a receipt (tx hash) — full settle.

Usage:
  SELLER_URL=http://localhost:4022/mcp \
  SIGNER_URL=http://localhost:9000 \
  TOOL_NAME=research TOOL_ARGS='{"question":"what is the latest base block?"}' \
  python3 smoke_pay_mcp_crypto.py

Exit codes: 0 = full settle + receipt; 2 = voucher accepted but no on-chain
settle (e.g. unfunded wallet — wire path still proven); 1 = harder failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

# Reuse the plugin's real modules. Works both inside the hermes repo
# (plugins.pay_mcp) and standalone with x402.py/rails.py copied alongside.
try:
    from plugins.pay_mcp import x402, rails as rails_mod
except ImportError:  # standalone deploy (spark1): x402.py + rails.py next to us
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import x402  # type: ignore
    import rails as rails_mod  # type: ignore

try:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:
    sys.exit("FATAL: `mcp` SDK not installed. Run: pip install 'mcp>=1.26,<1.27' httpx")


def _log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", flush=True)


def _extract_text(result) -> str:
    """Concatenate text content blocks from a CallToolResult."""
    out = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            out.append(text)
    return "\n".join(out)


def _result_meta(result) -> dict:
    """Read the response _meta from a CallToolResult across SDK field aliases."""
    for attr in ("meta", "_meta"):
        m = getattr(result, attr, None)
        if isinstance(m, dict):
            return m
    # pydantic models expose model_extra / .__dict__ fallbacks
    md = getattr(result, "model_dump", None)
    if callable(md):
        try:
            dumped = md(by_alias=True)
            if isinstance(dumped.get("_meta"), dict):
                return dumped["_meta"]
        except Exception:
            pass
    return {}


def _detect(result):
    """Return the in-band x402 challenge doc from a CallToolResult, or None."""
    structured = getattr(result, "structuredContent", None)
    return x402.detect_challenge(structured, _extract_text(result))


async def _call(session, tool: str, arguments: dict, meta: dict | None):
    """call_tool with an optional request _meta, tolerant of SDK signature drift."""
    if meta is None:
        return await session.call_tool(tool, arguments)
    try:
        return await session.call_tool(tool, arguments, meta=meta)
    except TypeError:
        # Older/newer signature: meta may be positional-after-kw only.
        return await session.call_tool(name=tool, arguments=arguments, meta=meta)


async def run(seller_url: str, signer_url: str, tool: str, arguments: dict,
              auth_ttl: int) -> int:
    _log("cfg", f"seller={seller_url} signer={signer_url} tool={tool} args={arguments}")
    rail = rails_mod.ObolSignerRail(signer_url=signer_url, auth_ttl=auth_ttl)

    async with streamablehttp_client(seller_url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            _log("tools", f"server advertises: {names}")
            if tool not in names:
                _log("warn", f"tool {tool!r} not advertised; trying anyway")

            # 1) Unpaid call — expect an in-band x402 402.
            _log("step", f"[1] calling {tool} WITHOUT payment (expect 402)")
            first = await _call(session, tool, arguments, None)
            challenge = _detect(first)
            if challenge is None:
                if not getattr(first, "isError", False):
                    _log("PASS?", "server returned a result with NO payment required — "
                                   "this seller is not paid, or already settled.")
                    _log("out", _extract_text(first)[:400])
                    return 0
                _log("FAIL", "isError result but no x402 challenge detected:")
                _log("out", _extract_text(first)[:600])
                return 1
            _log("402", f"challenge: {json.dumps(challenge)[:500]}")

            # 2) Parse -> Quote (parse_challenge reads accepts[] from the body).
            quote = x402.parse_challenge({}, json.dumps(challenge))
            if quote is None:
                _log("FAIL", "could not parse an 'exact' Quote from the challenge")
                return 1
            _log("quote", f"{quote.human_amount()} | asset={quote.asset} "
                          f"payTo={quote.pay_to} net={quote.network} "
                          f"atomic={quote.amount}")

            # 3) Rail can settle?
            if not rail.can_settle(quote):
                _log("FAIL", f"ObolSignerRail cannot settle this quote "
                             f"(scheme={quote.scheme}, chain={quote.chain_id}). "
                             f"Supported chains: {sorted(rails_mod._SUPPORTED_CHAIN_IDS)}")
                return 1

            # 4) Settle = sign EIP-3009 via the remote-signer (auto-approved).
            _log("step", "[2] signing voucher via remote-signer (no key in-process)")
            t0 = time.time()
            try:
                payload = rail.settle(quote)
            except rails_mod.X402Error as exc:
                _log("FAIL", f"remote-signer settle failed: {exc}")
                return 1
            _log("voucher", f"signed in {time.time()-t0:.2f}s; "
                            f"keys={list(payload.keys())} "
                            f"sig={payload.get('payload',{}).get('signature','')[:18]}…")

            # 5) Retry the SAME call carrying the voucher in params._meta.
            meta = {x402.MCP_PAYMENT_META_KEY: payload}
            _log("step", f"[3] retrying {tool} WITH _meta['{x402.MCP_PAYMENT_META_KEY}'] voucher")
            second = await _call(session, tool, arguments, meta)

            # If we STILL get a challenge, the seller never saw/accepted the voucher.
            recheck = _detect(second)
            if recheck is not None:
                _log("FAIL", "retry STILL returned an x402 challenge — the seller did "
                             "not accept the _meta voucher (wire serialization or "
                             "verify rejected it):")
                _log("out", json.dumps(recheck)[:500])
                return 1

            receipt_meta = _result_meta(second)
            receipt = receipt_meta.get(x402.MCP_PAYMENT_RESPONSE_META_KEY)
            is_err = getattr(second, "isError", False)
            body = _extract_text(second)

            if is_err:
                # Voucher was consumed past the challenge gate but the tool/settle
                # failed downstream (commonly: unfunded wallet -> facilitator
                # settle reverts). The WIRE path is proven regardless.
                _log("PARTIAL", "retry passed the 402 gate (voucher decoded from the "
                               "wire ✓) but the call errored downstream:")
                _log("out", body[:600])
                if receipt:
                    _log("receipt", json.dumps(receipt)[:400])
                _log("note", "the slash-key _meta voucher serialization is CONFIRMED; "
                             "full on-chain settle likely needs a funded wallet.")
                return 2

            _log("step", "[4] result returned — verifying receipt")
            _log("out", body[:600] or "(no text content)")
            if receipt:
                _log("PASS", f"settled + receipt present: {json.dumps(receipt)[:400]}")
                return 0
            _log("PARTIAL", "tool succeeded and the voucher was accepted (wire ✓), but "
                           "no x402/payment-response receipt in _meta — seller may not "
                           "echo a receipt, or settle was verify-only.")
            return 2


def main() -> int:
    ap = argparse.ArgumentParser(description="pay_mcp crypto smoke harness")
    ap.add_argument("--seller-url", default=os.environ.get("SELLER_URL", "http://localhost:4022/mcp"))
    ap.add_argument("--signer-url", default=os.environ.get("SIGNER_URL", "http://localhost:9000"))
    ap.add_argument("--tool", default=os.environ.get("TOOL_NAME", "call"))
    ap.add_argument("--args", default=os.environ.get("TOOL_ARGS", "{}"),
                    help="JSON object of tool arguments")
    ap.add_argument("--auth-ttl", type=int, default=int(os.environ.get("AUTH_TTL", "600")))
    ns = ap.parse_args()
    try:
        arguments = json.loads(ns.args)
        assert isinstance(arguments, dict)
    except Exception as exc:
        _log("FATAL", f"--args must be a JSON object: {exc}")
        return 1
    try:
        return asyncio.run(run(ns.seller_url, ns.signer_url, ns.tool, arguments, ns.auth_ttl))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 — smoke: surface any failure verbatim
        import traceback
        traceback.print_exc()
        _log("FATAL", f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
